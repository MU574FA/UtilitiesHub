/* Pure-JS exporters: genuine multi-sheet .xlsx, UTF-8 BOM .csv, clean WhatsApp text, and JSON */
(function (app) {
  'use strict';

  // --- CRC32 + Minimal Store ZIP for valid OOXML .xlsx ---
  const CRC_TABLE = (function () {
    const t = new Uint32Array(256);
    for (let i = 0; i < 256; i++) {
      let c = i;
      for (let k = 0; k < 8; k++) {
        c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
      }
      t[i] = c >>> 0;
    }
    return t;
  })();

  function crc32(bytes) {
    let crc = 0xFFFFFFFF;
    for (let i = 0; i < bytes.length; i++) {
      crc = CRC_TABLE[(crc ^ bytes[i]) & 0xFF] ^ (crc >>> 8);
    }
    return (crc ^ 0xFFFFFFFF) >>> 0;
  }

  function strToBytes(str) {
    return new TextEncoder().encode(str);
  }

  function buildZipStore(entries) {
    const localParts = [];
    const centralParts = [];
    let offset = 0;

    for (let i = 0; i < entries.length; i++) {
      const nameBytes = strToBytes(entries[i].name);
      const dataBytes = typeof entries[i].content === 'string' ? strToBytes(entries[i].content) : entries[i].content;
      const crc = crc32(dataBytes);
      const size = dataBytes.length;

      // Local File Header (30 bytes + name)
      const lh = new ArrayBuffer(30 + nameBytes.length);
      const lv = new DataView(lh);
      lv.setUint32(0, 0x04034b50, true);
      lv.setUint16(4, 20, true);
      lv.setUint16(6, 0x0800, true); // UTF-8 flag
      lv.setUint16(8, 0, true);      // Store
      lv.setUint16(10, 0, true);
      lv.setUint16(12, 0, true);
      lv.setUint32(14, crc, true);
      lv.setUint32(18, size, true);
      lv.setUint32(22, size, true);
      lv.setUint16(26, nameBytes.length, true);
      lv.setUint16(28, 0, true);
      new Uint8Array(lh, 30).set(nameBytes);

      localParts.push(new Uint8Array(lh), dataBytes);

      // Central Directory Header (46 bytes + name)
      const ch = new ArrayBuffer(46 + nameBytes.length);
      const cv = new DataView(ch);
      cv.setUint32(0, 0x02014b50, true);
      cv.setUint16(4, 20, true);
      cv.setUint16(6, 20, true);
      cv.setUint16(8, 0x0800, true);
      cv.setUint16(10, 0, true);
      cv.setUint16(12, 0, true);
      cv.setUint16(14, 0, true);
      cv.setUint32(16, crc, true);
      cv.setUint32(20, size, true);
      cv.setUint32(24, size, true);
      cv.setUint16(28, nameBytes.length, true);
      cv.setUint16(30, 0, true);
      cv.setUint16(32, 0, true);
      cv.setUint16(34, 0, true);
      cv.setUint16(36, 0, true);
      cv.setUint32(38, 0, true);
      cv.setUint32(42, offset, true);
      new Uint8Array(ch, 46).set(nameBytes);

      centralParts.push(new Uint8Array(ch));
      offset += 30 + nameBytes.length + size;
    }

    let cdSize = 0;
    centralParts.forEach(function (p) { cdSize += p.length; });

    const eocd = new ArrayBuffer(22);
    const ev = new DataView(eocd);
    ev.setUint32(0, 0x06054b50, true);
    ev.setUint16(4, 0, true);
    ev.setUint16(6, 0, true);
    ev.setUint16(8, entries.length, true);
    ev.setUint16(10, entries.length, true);
    ev.setUint32(12, cdSize, true);
    ev.setUint32(16, offset, true);
    ev.setUint16(20, 0, true);

    return new Blob(localParts.concat(centralParts, [new Uint8Array(eocd)]), {
      type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    });
  }

  function xmlEsc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function colLetter(n) {
    let s = '';
    while (n > 0) {
      const m = (n - 1) % 26;
      s = String.fromCharCode(65 + m) + s;
      n = Math.floor((n - 1) / 26);
    }
    return s;
  }

  function buildWorksheetXml(rows, colWidths) {
    let colsXml = '';
    if (colWidths && colWidths.length) {
      colsXml = '<cols>';
      for (let i = 0; i < colWidths.length; i++) {
        colsXml += '<col min="' + (i + 1) + '" max="' + (i + 1) + '" width="' + colWidths[i] + '" customWidth="1"/>';
      }
      colsXml += '</cols>';
    }

    let rowsXml = '';
    for (let r = 0; r < rows.length; r++) {
      const row = rows[r];
      const isHeader = r === 0;
      rowsXml += '<row r="' + (r + 1) + '">';
      for (let c = 0; c < row.length; c++) {
        const val = row[c];
        const ref = colLetter(c + 1) + (r + 1);
        const styleAttr = isHeader ? ' s="1"' : '';
        if (typeof val === 'number' && !isNaN(val)) {
          rowsXml += '<c r="' + ref + '"' + styleAttr + '><v>' + val + '</v></c>';
        } else {
          rowsXml += '<c r="' + ref + '" t="inlineStr"' + styleAttr + '><is><t>' + xmlEsc(val) + '</t></is></c>';
        }
      }
      rowsXml += '</row>';
    }

    return '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
      '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>' +
      colsXml +
      '<sheetData>' + rowsXml + '</sheetData>' +
      '</worksheet>';
  }

  function buildXlsxBlob(parsed) {
    const items = parsed.items || [];

    // Sheet 1: Stock Items
    const s1 = [['Line #', 'Date', 'Cold Room', 'Category', 'Item (English)', 'Item (Arabic)', 'Qty', 'Unit', 'Weight (g)', 'Confidence', 'Tier', 'Rule', 'Note', 'Raw Line']];
    items.forEach(function (it) {
      s1.push([
        it.lineNo, it.date || '', it.room || '', it.category || '',
        it.canonicalEn || '', it.canonicalAr || '', Number(it.qty) || 0,
        it.unit || 'Pallet', it.weightG || '', Math.round((it.confidence || 0) * 100) + '%',
        it.tier || '', it.ruleName || '', it.note || '', it.raw || ''
      ]);
    });

    // Sheet 2: Summary by Item
    const byItem = Object.create(null);
    items.forEach(function (it) {
      const key = (it.canonicalEn || '') + '||' + (it.canonicalAr || '') + '||' + (it.unit || '');
      if (!byItem[key]) {
        byItem[key] = { cat: it.category || '', en: it.canonicalEn || '', ar: it.canonicalAr || '', unit: it.unit || '', qty: 0, lines: 0 };
      }
      byItem[key].qty += Number(it.qty) || 0;
      byItem[key].lines += 1;
    });
    const s2 = [['Category', 'Item (English)', 'Item (Arabic)', 'Total Qty', 'Unit', 'Line Count']];
    Object.values(byItem)
      .sort(function (a, b) { return b.qty - a.qty; })
      .forEach(function (r) { s2.push([r.cat, r.en, r.ar, r.qty, r.unit, r.lines]); });

    // Sheet 3: Summary by Date
    const byDate = Object.create(null);
    items.forEach(function (it) {
      const d = it.date || '(No Date)';
      if (!byDate[d]) byDate[d] = { date: d, qty: 0, count: 0 };
      byDate[d].qty += Number(it.qty) || 0;
      byDate[d].count += 1;
    });
    const s3 = [['Production Date', 'Total Qty', 'Line Items']];
    Object.values(byDate).forEach(function (r) { s3.push([r.date, r.qty, r.count]); });

    // Sheet 4: Audit & Checksums
    const cs = parsed.checksum || {};
    const s4 = [
      ['Metric', 'Value'],
      ['Report Type', parsed.reportType || ''],
      ['Checksum Status', (cs.status || 'none').toUpperCase()],
      ['Parsed Total', cs.parsedTotal || 0],
      ['Reported Total', cs.reportedTotal != null ? cs.reportedTotal : 'N/A'],
      ['Difference', cs.diff || 0],
      ['Total Items', items.length],
      ['Unparsed Numeric Lines', (parsed.stats && parsed.stats.unparsedCount) || 0],
      ['Fallback / Low Confidence Items', (parsed.stats && parsed.stats.fallbackCount) || 0],
      ['Bilingual Conflicts', (parsed.stats && parsed.stats.conflictCount) || 0]
    ];

    const stylesXml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
      '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/></font></fonts>' +
      '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF1E3A5F"/></patternFill></fill></fills>' +
      '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>' +
      '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
      '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/></cellXfs>' +
      '</styleSheet>';

    const contentTypes = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
      '<Default Extension="xml" ContentType="application/xml"/>' +
      '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>' +
      '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>' +
      '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' +
      '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' +
      '<Override PartName="/xl/worksheets/sheet3.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' +
      '<Override PartName="/xl/worksheets/sheet4.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' +
      '</Types>';

    const rootRels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
      '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>' +
      '</Relationships>';

    const wbXml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">' +
      '<sheets>' +
      '<sheet name="Stock Items" sheetId="1" r:id="rId1"/>' +
      '<sheet name="Summary by Item" sheetId="2" r:id="rId2"/>' +
      '<sheet name="Summary by Date" sheetId="3" r:id="rId3"/>' +
      '<sheet name="Audit &amp; Checksums" sheetId="4" r:id="rId4"/>' +
      '</sheets></workbook>';

    const wbRels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
      '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>' +
      '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>' +
      '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet3.xml"/>' +
      '<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet4.xml"/>' +
      '<Relationship Id="rId5" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>' +
      '</Relationships>';

    return buildZipStore([
      { name: '[Content_Types].xml', content: contentTypes },
      { name: '_rels/.rels', content: rootRels },
      { name: 'xl/workbook.xml', content: wbXml },
      { name: 'xl/_rels/workbook.xml.rels', content: wbRels },
      { name: 'xl/styles.xml', content: stylesXml },
      { name: 'xl/worksheets/sheet1.xml', content: buildWorksheetXml(s1, [8, 13, 12, 22, 30, 26, 10, 10, 12, 12, 10, 24, 20, 42]) },
      { name: 'xl/worksheets/sheet2.xml', content: buildWorksheetXml(s2, [22, 32, 28, 12, 12, 12]) },
      { name: 'xl/worksheets/sheet3.xml', content: buildWorksheetXml(s3, [18, 14, 14]) },
      { name: 'xl/worksheets/sheet4.xml', content: buildWorksheetXml(s4, [30, 26]) }
    ]);
  }

  function buildCsvString(parsed) {
    const rows = [['Line #', 'Date', 'Cold Room', 'Category', 'Item (English)', 'Item (Arabic)', 'Qty', 'Unit', 'Weight (g)', 'Confidence', 'Tier', 'Note']];
    (parsed.items || []).forEach(function (it) {
      rows.push([
        it.lineNo, it.date || '', it.room || '', it.category || '',
        it.canonicalEn || '', it.canonicalAr || '', it.qty,
        it.unit || '', it.weightG || '', Math.round((it.confidence || 0) * 100) + '%',
        it.tier || '', it.note || ''
      ]);
    });
    const csv = rows.map(function (r) {
      return r.map(function (cell) {
        const s = String(cell == null ? '' : cell).replace(/"/g, '""');
        return '"' + s + '"';
      }).join(',');
    }).join('\r\n');
    return '\uFEFF' + csv;
  }

  function formatCleanWhatsApp(parsed, langMode, groupBy) {
    const items = parsed.items || [];
    const lines = ['*' + (parsed.reportType || 'Stock Report') + '*'];
    const grpKey = groupBy || 'date';

    const groups = Object.create(null);
    items.forEach(function (it) {
      let k = 'All Items';
      if (grpKey === 'date') k = it.date ? ('Date ' + it.date) : 'General';
      else if (grpKey === 'category') k = it.category || 'General';
      else if (grpKey === 'room') k = it.room || 'General';
      if (!groups[k]) groups[k] = [];
      groups[k].push(it);
    });

    Object.keys(groups).forEach(function (g) {
      lines.push('');
      lines.push('*' + g + '*');
      groups[g].forEach(function (it) {
        const roomTag = it.room && grpKey !== 'room' ? (' (' + it.room + ')') : '';
        const unitTag = it.unit && it.unit !== 'Pallet' ? (' ' + it.unit) : '';
        if (langMode === 'en') {
          lines.push(it.canonicalEn + ' : *' + it.qty + '*' + unitTag + roomTag);
        } else if (langMode === 'ar') {
          lines.push(it.canonicalAr + ' : *' + it.qty + '*' + unitTag + roomTag);
        } else {
          lines.push(it.canonicalEn + ' : *' + it.qty + '*' + unitTag + roomTag + ' / ' + it.canonicalAr);
        }
      });
    });

    lines.push('');
    lines.push('*Total : ' + ((parsed.checksum && parsed.checksum.parsedTotal) || 0) + '*');
    return lines.join('\n');
  }

  function triggerDownload(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    setTimeout(function () {
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    }, 200);
  }

  app.Exporter = {
    exportXlsx: function (parsed, filename) {
      const blob = buildXlsxBlob(parsed);
      triggerDownload(blob, filename || ('cold-store-report-' + Date.now() + '.xlsx'));
    },
    exportCsv: function (parsed, filename) {
      const blob = new Blob([buildCsvString(parsed)], { type: 'text/csv;charset=utf-8;' });
      triggerDownload(blob, filename || ('cold-store-report-' + Date.now() + '.csv'));
    },
    exportJson: function (obj, filename) {
      const blob = new Blob([JSON.stringify(obj, null, 2)], { type: 'application/json;charset=utf-8;' });
      triggerDownload(blob, filename || ('cold-store-export-' + Date.now() + '.json'));
    },
    formatCleanWhatsApp: formatCleanWhatsApp
  };
})(window.ColdStoreApp = window.ColdStoreApp || {});
