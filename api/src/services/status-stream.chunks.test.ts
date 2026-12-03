import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { snapshotChunks, SNAPSHOT_CHUNK } from "./status-stream.js";

describe("snapshotChunks", () => {
  it("returns one empty chunk for an empty list so a client still gets a frame", () => {
    assert.deepEqual(snapshotChunks([]), [[]]);
  });
  it("splits into SNAPSHOT_CHUNK-sized groups with a short tail", () => {
    const seats = Array.from({ length: 20 }, (_, i) => i);
    const chunks = snapshotChunks(seats);
    assert.equal(SNAPSHOT_CHUNK, 8);
    assert.deepEqual(chunks.map((c) => c.length), [8, 8, 4]);
    assert.deepEqual(chunks.flat(), seats);
  });
});
