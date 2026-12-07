const SPREADSHEET_ID = "1o-fNJFaLhUBlvTntAr7ZU84RHxm-IkLwcyX7DAhUF7s";
const ANNUAL_SHEET_NAME = "各年度活動報名人數總表";
const CATEGORY_SHEET_NAME = "各類活動報名人數總計表";
const DASHBOARD_CHART_SHEET_NAME = "各年度報名人數圖";
const MAX_DASHBOARD_IMAGE_BYTES = 2 * 1024 * 1024;
const MAX_DASHBOARD_IMAGE_PIXELS = 1000000;
const ANNUAL_HEADERS = [
  "年份",
  "祭改人數",
  "300元光明燈",
  "500元光明燈",
  "300元太歲",
  "500元太歲",
  "1000元年斗",
  "3000元年斗",
  "5000元年斗",
  "6000元年斗",
  "全家補運人數",
  "補財庫人數",
  "六月補運人數",
  "九月補運人數",
  "六月補財庫人數",
  "九月補財庫人數",
  "普度人數",
];
const CATEGORY_HEADERS = [
  "年份",
  "祭改總計",
  "光明燈總計",
  "太歲總計",
  "正月年斗總計",
  "全家補運總計",
  "個人補運總計",
  "補財庫總計",
  "普度總計",
];

const LOAD_CACHE_KEY = "ANNUAL_SUMMARY_CACHE_V1";
const LOAD_CACHE_TTL_SECONDS = 120;

function doPost(event) {
  try {
    const request = JSON.parse(event.postData.contents);
    authorize_(request.token);

    if (request.action === "load") {
      return jsonOutput_({
        ok: true,
        annual_summary: readAnnualSummaryCached_(),
      });
    }

    if (request.action === "sync") {
      validateTable_(request.annual_summary, ANNUAL_HEADERS);
      validateTable_(request.category_totals, CATEGORY_HEADERS);
      writeTable_(ANNUAL_SHEET_NAME, request.annual_summary, ANNUAL_HEADERS);
      writeTable_(
        CATEGORY_SHEET_NAME,
        request.category_totals,
        CATEGORY_HEADERS,
      );
      CacheService.getScriptCache().remove(LOAD_CACHE_KEY);
      return jsonOutput_({ ok: true });
    }

    if (request.action === "save_chart") {
      saveDashboardChart_(request.chart);
      return jsonOutput_({ ok: true });
    }

    throw new Error("Unsupported action.");
  } catch (error) {
    return jsonOutput_({
      ok: false,
      error: String(error && error.message ? error.message : error),
    });
  }
}

function saveDashboardChart_(chart) {
  if (
    !chart ||
    typeof chart.image !== "string" ||
    !/^[A-Za-z0-9+/]+={0,2}$/.test(chart.image) ||
    typeof chart.activity !== "string" ||
    !Array.isArray(chart.years) ||
    chart.years.length === 0 ||
    !chart.years.every(
      (year) => Number.isSafeInteger(year) && year >= 2000 && year <= 2100,
    ) ||
    !Array.isArray(chart.options) ||
    chart.options.length === 0 ||
    !chart.options.every((option) => typeof option === "string")
  ) {
    throw new Error("圖表截圖資料格式不正確。");
  }

  const imageBytes = Utilities.base64Decode(chart.image);
  if (imageBytes.length > MAX_DASHBOARD_IMAGE_BYTES) {
    throw new Error("圖表截圖檔案不可大於 2 MB。");
  }
  const pngSignature = [137, 80, 78, 71, 13, 10, 26, 10];
  if (
    imageBytes.length < 24 ||
    !pngSignature.every((byte, index) => (imageBytes[index] & 0xff) === byte)
  ) {
    throw new Error("圖表截圖不是有效的 PNG 檔案。");
  }
  const imageWidth = readPngUint32_(imageBytes, 16);
  const imageHeight = readPngUint32_(imageBytes, 20);
  if (
    imageWidth === 0 ||
    imageHeight === 0 ||
    imageWidth * imageHeight > MAX_DASHBOARD_IMAGE_PIXELS
  ) {
    throw new Error("圖表截圖不可超過 100 萬像素。");
  }

  const sheet = getOrCreateSheet_(DASHBOARD_CHART_SHEET_NAME);
  const metadataRow = getNextDashboardChartRow_(sheet);
  const imageRow = metadataRow + 1;
  const savedAt = new Date();
  const filename = `dashboard-${savedAt.getTime()}.png`;
  const image = sheet.insertImage(
    Utilities.newBlob(imageBytes, "image/png", filename),
    1,
    imageRow,
  );
  image.setWidth(imageWidth);
  image.setHeight(imageHeight);
  image.setAltTextTitle(`${chart.activity}歷年報名人數比較`);
  image.setAltTextDescription(
    `年份：${chart.years.join("、")}；項目／月份：${chart.options.join("、")}`,
  );
  sheet
    .getRange(metadataRow, 1, 1, 8)
    .setValues([
      [
        "活動",
        chart.activity,
        "年份",
        chart.years.join("、"),
        "項目／月份",
        chart.options.join("、"),
        "儲存時間",
        savedAt,
      ],
    ]);
  sheet.getRange(metadataRow, 8).setNumberFormat("yyyy-mm-dd hh:mm:ss");
}

function readPngUint32_(bytes, offset) {
  return (
    (bytes[offset] & 0xff) * 0x1000000 +
    (bytes[offset + 1] & 0xff) * 0x10000 +
    (bytes[offset + 2] & 0xff) * 0x100 +
    (bytes[offset + 3] & 0xff)
  );
}

function getNextDashboardChartRow_(sheet) {
  let nextRow = Math.max(1, sheet.getLastRow() + 1);
  sheet.getImages().forEach((image) => {
    let remainingHeight = image.getHeight();
    let row = image.getAnchorCell().getRow();
    while (remainingHeight > 0) {
      remainingHeight -= sheet.getRowHeight(row);
      row += 1;
    }
    nextRow = Math.max(nextRow, row + 1);
  });
  return nextRow;
}

function readAnnualSummaryCached_() {
  const cache = CacheService.getScriptCache();
  const cachedRaw = cache.get(LOAD_CACHE_KEY);
  if (cachedRaw !== null) {
    return JSON.parse(cachedRaw);
  }

  const summary = readAnnualSummary_();
  cache.put(
    LOAD_CACHE_KEY,
    JSON.stringify(summary),
    LOAD_CACHE_TTL_SECONDS,
  );
  return summary;
}

function authorize_(providedToken) {
  const expectedToken = PropertiesService.getScriptProperties().getProperty(
    "SYNC_TOKEN",
  );
  if (!expectedToken || providedToken !== expectedToken) {
    throw new Error("Unauthorized.");
  }
}

function readAnnualSummary_() {
  const sheet = getOrCreateSheet_(ANNUAL_SHEET_NAME);
  const values = sheet.getDataRange().getValues();
  if (values.length < 2 || values[0].every((value) => value === "")) {
    return null;
  }

  const headers = values[0].map(String);
  if (
    headers.length !== ANNUAL_HEADERS.length ||
    !ANNUAL_HEADERS.every((header, index) => headers[index] === header)
  ) {
    throw new Error(
      `工作表「${ANNUAL_SHEET_NAME}」欄位不符，請由系統同步建立表頭。`,
    );
  }

  const rows = values
    .slice(1)
    .filter((row) => row[0] !== "")
    .map((row) => row.map((value) => Number(value)));
  rows.forEach((row) => validateNumericRow_(row, ANNUAL_HEADERS.length));
  return { headers: ANNUAL_HEADERS, rows: rows };
}

function validateTable_(table, expectedHeaders) {
  if (
    !table ||
    !Array.isArray(table.headers) ||
    !Array.isArray(table.rows) ||
    table.headers.length !== expectedHeaders.length ||
    !expectedHeaders.every(
      (header, index) => table.headers[index] === header,
    )
  ) {
    throw new Error("報表欄位格式不正確。");
  }
  table.rows.forEach((row) =>
    validateNumericRow_(row, expectedHeaders.length),
  );
}

function validateNumericRow_(row, expectedLength) {
  if (
    !Array.isArray(row) ||
    row.length !== expectedLength ||
    row.some(
      (value) =>
        typeof value !== "number" ||
        !Number.isSafeInteger(value) ||
        value < 0,
    )
  ) {
    throw new Error("報表資料必須是非負整數。");
  }
}

function writeTable_(sheetName, table, expectedHeaders) {
  const sheet = getOrCreateSheet_(sheetName);
  const values = [expectedHeaders, ...table.rows];
  sheet.clearContents();
  sheet.getRange(1, 1, values.length, expectedHeaders.length).setValues(values);
}

function getOrCreateSheet_(name) {
  const spreadsheet = SpreadsheetApp.openById(SPREADSHEET_ID);
  return spreadsheet.getSheetByName(name) || spreadsheet.insertSheet(name);
}

function jsonOutput_(value) {
  return ContentService.createTextOutput(JSON.stringify(value)).setMimeType(
    ContentService.MimeType.JSON,
  );
}