import time
import requests
from urllib.parse import urlsplit
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from .utils import BaseRequest
import PIL.Image
import io
import base64
from ..wavespeed_upload import upload_bytes
from ..wavespeed_client_info import get_client_headers


# Polling tolerance, aligned with wavespeed-python (api/client.py): transient
# failures on the result GET are retried with growing backoff (1s * (n + 1)).
# Task submission (POST) is single-shot and is never retried on status/read
# errors, because a retried submit can create a second paid task.
POLL_RETRYABLE_STATUS = (429, 500, 502, 503, 504)
# Per-request timeouts by request type (seconds). There is no overall wait cap.
GET_TIMEOUT_SECONDS = 30  # result polling and read-only GETs
SUBMIT_TIMEOUT_SECONDS = 60  # async task submit POST (a timeout here is an ambiguous outcome)
POLL_MAX_RETRIES = 5
POLL_BACKOFF_SECONDS = 1.0


class TransientHTTPError(Exception):
    """A poll GET returned a retryable HTTP status."""

    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


class WaveSpeedClient:
    """
    WaveSpeed AI API Client

    This class handles the core communication with the WaveSpeed AI API.
    """

    BASE_URL = "https://api.wavespeed.ai"

    def _api_url(self, endpoint):
        """Join an API path onto BASE_URL; refuse anything that leaves the API host.

        The path comes from the workflow (model_id), so a crafted value such as
        "@other.host/x" must never send the Authorization header elsewhere.
        """
        url = f"{self.BASE_URL}{endpoint}"
        if not isinstance(endpoint, str) or not endpoint.startswith("/") or \
                urlsplit(url).netloc != urlsplit(self.BASE_URL).netloc:
            raise ValueError(f"Invalid WaveSpeed API path: {endpoint!r}")
        return url

    def __init__(self, api_key):
        """
        Initialize WaveSpeed AI API client

        Args:
            api_key (str): WaveSpeed AI API key
        """
        self.api_key = api_key

        self.headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", **get_client_headers()}

        # Create session with connection pooling and retry strategy
        self.session = requests.Session()

        # Configure retry strategy
        retry_strategy = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            connect=3,  # Retry connection failures
        )

        # Configure adapter with timeouts
        adapter = HTTPAdapter(
            max_retries=retry_strategy,
            pool_connections=10,
            pool_maxsize=20
        )

        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

        # Polling session: no urllib3 retries, check_task_status owns the retry
        # loop so the total tolerance (and the task id in errors) is explicit.
        self.poll_session = requests.Session()
        poll_adapter = HTTPAdapter(max_retries=0, pool_connections=10, pool_maxsize=20)
        self.poll_session.mount("http://", poll_adapter)
        self.poll_session.mount("https://", poll_adapter)

    def post(self, endpoint, payload, timeout=SUBMIT_TIMEOUT_SECONDS):
        """
        Send POST request to WaveSpeed AI API

        Args:
            endpoint (str): API endpoint
            payload (dict): Request payload
            timeout (float, optional): Request timeout in seconds

        Returns:
            dict: API response
        """
        url = self._api_url(endpoint)
        # Use tuple for timeout: (connect_timeout, read_timeout)
        connect_timeout = min(15, timeout / 4)  # Up to 15s for connection, or 1/4 of total timeout
        read_timeout = timeout
        timeout_tuple = (connect_timeout, read_timeout)

        response = self.session.post(url, headers=self.headers, json=payload, timeout=timeout_tuple)

        if response.status_code == 401:
            raise Exception("WaveSpeed rejected the API key. Check it at https://wavespeed.ai/accesskey and update it in Settings → WaveSpeed")

        if response.status_code != 200:
            error_message = f"Error: {response.status_code}"
            try:
                error_data = response.json()
                if "message" in error_data:
                    error_message = f"Error: {error_data['message']}"
            except:
                pass
            raise Exception(error_message)

        response_data = response.json()
        if isinstance(response_data, dict) and 'code' in response_data:
            if response_data['code'] == 401:
                raise Exception("WaveSpeed rejected the API key. Check it at https://wavespeed.ai/accesskey and update it in Settings → WaveSpeed")
            if response_data['code'] != 200:
                raise Exception(f"API Error: {response_data.get('message', 'Unknown error')}")
            return response_data.get('data', {})
        return response_data

    def get(self, endpoint, params=None, timeout=GET_TIMEOUT_SECONDS, session=None, raise_transient=False):
        """
        Send GET request to WaveSpeed AI API

        Args:
            endpoint (str): API endpoint
            params (dict, optional): Query parameters
            timeout (float, optional): Request timeout in seconds

        Returns:
            dict: API response
        """
        url = self._api_url(endpoint)
        # Use tuple for timeout: (connect_timeout, read_timeout)
        connect_timeout = min(10, timeout / 3)  # Up to 10s for connection, or 1/3 of total timeout
        read_timeout = timeout
        timeout_tuple = (connect_timeout, read_timeout)

        response = (session or self.session).get(url, headers=self.headers, params=params, timeout=timeout_tuple)

        if raise_transient and response.status_code in POLL_RETRYABLE_STATUS:
            raise TransientHTTPError(response.status_code, f"Error: {response.status_code}")

        if response.status_code != 200:
            error_message = f"Error: {response.status_code}"
            try:
                error_data = response.json()
                if "error" in error_data:
                    error_message = f"Error: {error_data['error']}"
            except:
                pass
            raise Exception(error_message)

        response_data = response.json()
        if isinstance(response_data, dict) and 'code' in response_data:
            if response_data['code'] != 200:
                raise Exception(f"API Error: {response_data.get('message', 'Unknown error')}")
            return response_data.get('data', {})
        return response_data

    def check_task_status(self, request_id):
        """
        Check the status of a task

        Args:
            request_id (str): Task ID

        Returns:
            dict: Task status information, including status, progress, output, etc.
        """
        if not request_id:
            raise Exception("No valid task ID provided")
        # Use 30s timeout for status checks - these should be quick
        endpoint = f"/api/v3/predictions/{request_id}/result"
        for attempt in range(POLL_MAX_RETRIES + 1):
            try:
                return self.get(endpoint, timeout=GET_TIMEOUT_SECONDS, session=self.poll_session, raise_transient=True)
            except (TransientHTTPError, requests.exceptions.RequestException) as e:
                if attempt >= POLL_MAX_RETRIES:
                    raise Exception(
                        f"Failed to get status of task {request_id} after {POLL_MAX_RETRIES + 1} attempts: "
                        f"{e}. The task may still be running on WaveSpeed; check it in your dashboard."
                    ) from e
                time.sleep(POLL_BACKOFF_SECONDS * (attempt + 1))
            except Exception as e:
                raise Exception(f"Failed to get status of task {request_id}: {e}") from e

    def wait_for_task(self, request_id, polling_interval=5, timeout=None, on_wait=None):
        """
        Wait for task completion and return the result

        Args:
            request_id (str, optional): Task ID.
            polling_interval (int): Polling interval in seconds.
            timeout (int, optional): Maximum time to wait in seconds. None/0 (default) means
                no overall cap: wait until the task reaches a terminal status (tasks can run
                for hours). Per-request timeouts and poll retries still apply.

        Returns:
            dict: Task result.

        Raises:
            Exception: If the task fails, is cancelled/timed out/deleted, or a positive
                `timeout` elapses first.

        `on_wait`, if given, is called about once a second while waiting; it may raise to stop
        the wait (ComfyUI's interrupt check). The task itself is not cancelled.
        """
        if not request_id:
            raise Exception("No valid task ID provided")

        start_time = time.time()
        while not timeout or time.time() - start_time < timeout:
            task_status = self.check_task_status(request_id)
            status = task_status.get("status")

            if status == "completed":
                return task_status
            elif status in ("failed", "cancelled", "timeout", "deleted"):
                error_message = task_status.get("error") or f"Task ended with status: {status}"
                raise Exception(error_message)

            # Sleep in one-second slices so a cancel is noticed quickly.
            for _ in range(max(1, int(polling_interval))):
                if on_wait:
                    on_wait()
                time.sleep(1)

        raise Exception("Task timed out")

    def send_request(self, request: BaseRequest, wait_for_completion=True, polling_interval=5, timeout=None, on_wait=None):
        """
        Sends an API request using a request object.

        Args:
            request (BaseRequest): The request object containing payload and endpoint logic.
            wait_for_completion (bool, optional): Whether to wait for task completion.
            polling_interval (int): Polling interval in seconds.
            timeout (int, optional): Overall wait cap in seconds; None/0 = no cap.

        Returns:
            dict: API response or task result.
        """
        payload = request.build_payload()
        payload["enable_base64_output"] = False
        if "seed" in payload:
            payload["seed"] = payload["seed"] % 9999999999 if payload["seed"] != -1 else -1

        # Use appropriate timeout for initial request submission
        response = self.post(request.get_api_path(), payload, timeout=SUBMIT_TIMEOUT_SECONDS)

        request_id = response.get("id")
        if not request_id:
            raise Exception("No request ID in response")

        if not wait_for_completion:
            return {"request_id": request_id, "status": "processing"}

        task_result = self.wait_for_task(request_id, polling_interval=polling_interval, timeout=timeout, on_wait=on_wait)
        return task_result

    def upload_file(self, image: PIL.Image.Image):
        """
        Upload a file to WaveSpeed AI API

        Args:
            image (PIL.Image.Image): Image to be uploaded

        Returns:
            dict: API response containing the uploaded file information
        """
        buffered = io.BytesIO()
        image.save(buffered, format="PNG")
        return upload_bytes(buffered.getvalue(), "image.png", "image/png", self.api_key, self.BASE_URL, self.session)


    def upload_file_with_type(self, file_path: str, file_type: str):
        """
        Upload a video to WaveSpeed AI API

        Args:
            video_path (str): Path to the video to be uploaded
        """
        if "video" in file_type:
            file_name = "video.mp4"
        elif "image" in file_type:
            file_name = "image.png"
        elif "audio" in file_type:
            file_name = "audio.mp3"
        else:
            raise Exception("Invalid file type")
        with open(file_path, "rb") as file:
            file_bytes = file.read()
        return upload_bytes(file_bytes, file_name, file_type, self.api_key, self.BASE_URL, self.session)
