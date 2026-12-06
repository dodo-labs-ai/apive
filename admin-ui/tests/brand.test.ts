import assert from "node:assert/strict";

import { BRAND_INITIALS, BRAND_NAME, BRAND_SUBTITLE, BRAND_LOGO_TITLE } from "../src/brand.js";

assert.equal(BRAND_NAME, "Apive");
assert.equal(BRAND_INITIALS, "AP");
assert.equal(BRAND_SUBTITLE, "Agent memory admin");
assert.equal(BRAND_LOGO_TITLE, "Apive logo");
