import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

// The parameter module has no imports, so it loads as a data URL (as test_model_cache.mjs does).
const source = await readFile(new URL("../web/predictor/parameters.js", import.meta.url), "utf8");
const { mediaTypeOf, parseModelParameters } = await import(`data:text/javascript;base64,${Buffer.from(source).toString("base64")}`);

// The cases api-server's pkg/openapi/field_class.go runs (synced by its
// scripts/sync-field-classification-cases.sh). An upload or a drawing of a media kind is that
// kind here; everything else, uploads of other files included, is an ordinary parameter ("file").
const { cases } = JSON.parse(await readFile(new URL("./fixtures/field_classification_cases.json", import.meta.url), "utf8"));
assert.ok(cases.length > 0);
for (const c of cases) {
    const want = c.class && ["image", "video", "audio"].includes(c.kind) ? c.kind : "file";
    assert.equal(mediaTypeOf(c.schema), want, c.note);
}

// LoRA lists are recognised by their control, and parameters carry their media type.
assert.equal(mediaTypeOf({ type: "array", "x-ui-component": "loras" }), "lora");
const params = parseModelParameters({
    properties: {
        image: { type: "string", "x-ui-component": "uploader", "x-accept": "image/*" },
        images: { type: "array", items: { type: "string" }, "x-ui-component": "uploaders", "x-accept": "image/*" },
        num_images: { type: "integer" },
        loras: { type: "array", items: { type: "object", properties: { path: { type: "string" } } }, "x-ui-component": "loras" },
        legacy_image: { type: "string" },
    },
});
assert.deepEqual(Object.fromEntries(params.map(p => [p.name, p.mediaType])), {
    image: "image", images: "image", num_images: "file", loras: "lora", legacy_image: "file",
});
assert.equal(params.find(p => p.name === "loras").isObjectArray, undefined, "LoRA lists keep their input slots");
console.log(`field classification: ${cases.length} shared cases and parameter media types passed`);
