/* Zero-dependency pure-JS ZIP reader for WhatsApp .zip exports */
(function (app) {
  'use strict';

  async function inflateRaw(compressedBytes) {
    if (typeof DecompressionStream === 'undefined') {
      throw new Error('This browser does not support DecompressionStream. Please extract the .txt file from the .zip and drop the .txt file instead.');
    }
    const ds = new DecompressionStream('deflate-raw');
    const writer = ds.writable.getWriter();
    writer.write(compressedBytes);
    writer.close();
    const res = await new Response(ds.readable).arrayBuffer();
    return new Uint8Array(res);
  }

  function decodeFilename(bytes) {
    return new TextDecoder('utf-8', { fatal: false }).decode(bytes);
  }

  /**
   * Parses End of Central Directory & Central Directory for reliable sizes even with data descriptors.
   */
  async function extractTxtFromZip(arrayBuffer) {
    const view = new DataView(arrayBuffer);
    const bytes = new Uint8Array(arrayBuffer);
    const len = bytes.length;

    // Locate EOCD signature 0x06054b50 from end
    let eocdOffset = -1;
    const minSearch = Math.max(0, len - 65557);
    for (let i = len - 22; i >= minSearch; i--) {
      if (view.getUint32(i, true) === 0x06054b50) {
        eocdOffset = i;
        break;
      }
    }
    if (eocdOffset === -1) {
      throw new Error('Not a valid ZIP archive (EOCD header not found).');
    }

    const totalEntries = view.getUint16(eocdOffset + 10, true);
    const cdOffset = view.getUint32(eocdOffset + 16, true);

    const files = [];
    let ptr = cdOffset;
    for (let idx = 0; idx < totalEntries; idx++) {
      if (ptr + 46 > len || view.getUint32(ptr, true) !== 0x02014b50) {
        break;
      }
      const method = view.getUint16(ptr + 10, true);
      const compSize = view.getUint32(ptr + 20, true);
      const uncompSize = view.getUint32(ptr + 24, true);
      const nameLen = view.getUint16(ptr + 28, true);
      const extraLen = view.getUint16(ptr + 30, true);
      const commentLen = view.getUint16(ptr + 32, true);
      const localHeaderOffset = view.getUint32(ptr + 42, true);
      const name = decodeFilename(bytes.subarray(ptr + 46, ptr + 46 + nameLen));

      ptr += 46 + nameLen + extraLen + commentLen;

      if (name.toLowerCase().endsWith('.txt')) {
        // Read local file header to find exact data start
        if (localHeaderOffset + 30 > len || view.getUint32(localHeaderOffset, true) !== 0x04034b50) {
          continue;
        }
        const lhNameLen = view.getUint16(localHeaderOffset + 26, true);
        const lhExtraLen = view.getUint16(localHeaderOffset + 28, true);
        const dataStart = localHeaderOffset + 30 + lhNameLen + lhExtraLen;
        const compBytes = bytes.subarray(dataStart, dataStart + compSize);

        let rawBytes;
        if (method === 0) {
          rawBytes = compBytes;
        } else if (method === 8) {
          rawBytes = await inflateRaw(compBytes);
        } else {
          throw new Error('Unsupported ZIP compression method (' + method + ') for ' + name);
        }

        const text = new TextDecoder('utf-8', { fatal: false }).decode(rawBytes).replace(/^\uFEFF/, '');
        files.push({ name: name, size: uncompSize, text: text });
      }
    }

    if (!files.length) {
      throw new Error('No .txt chat file found inside this ZIP archive.');
    }
    // Prefer largest .txt file if multiple exist
    files.sort(function (a, b) { return b.size - a.size; });
    return files[0];
  }

  app.ZipReader = {
    extractTxtFromZip: extractTxtFromZip
  };
})(window.ColdStoreApp = window.ColdStoreApp || {});
