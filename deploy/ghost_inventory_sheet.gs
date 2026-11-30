/** @OnlyCurrentDoc */

const GHOST_SHEET_ID = '1K1hAq0B0ECjBYwKrbOaQPONRSJAcqVrKp_rMc4Vodx8';
const GHOST_ENDPOINT = 'https://scanner-dashboard-production-717335a5.up.railway.app/api/ghost-inventory/sync';

function installGhostInventory() {
  syncGhostInventory();
  if (!ScriptApp.getProjectTriggers().some(trigger => trigger.getHandlerFunction() === 'syncGhostInventory')) {
    ScriptApp.newTrigger('syncGhostInventory').timeBased().everyMinutes(5).create();
  }
}

function syncGhostInventory() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) return;
  try {
    const sheet = SpreadsheetApp.getActiveSpreadsheet();
    if (sheet.getId() !== GHOST_SHEET_ID) throw new Error('Unexpected spreadsheet');
    const token = PropertiesService.getScriptProperties().getProperty('GHOST_RELAY_TOKEN');
    if (!token) throw new Error('Missing Railway tracker credential');
    const [opportunities, manual, changes, status] = [0, 101, 102, 103].map(id =>
      sheet.getSheets().find(tab => tab.getSheetId() === id));
    if ([opportunities, manual, changes, status].some(tab => !tab)) throw new Error('Tracker tab missing');
    const rows = Math.max(manual.getLastRow() - 1, 0);
    const listings = rows ? manual.getRange(2, 1, rows, 4).getValues().filter(row =>
      String(row[3]).trim().toUpperCase() === 'LISTED') : [];
    const response = UrlFetchApp.fetch(GHOST_ENDPOINT, {
      method: 'post', contentType: 'application/json', headers: {Authorization: 'Bearer ' + token},
      payload: JSON.stringify({listings}), muteHttpExceptions: true, followRedirects: false,
    });
    if (response.getResponseCode() !== 200) throw new Error('Railway tracker HTTP ' + response.getResponseCode());
    const {board, enabled} = JSON.parse(response.getContentText());
    if (!enabled || !board) return;
    const at = new Date(board.at);
    if (!Number.isFinite(at.getTime()) || Date.now() - at.getTime() > 11 * 60 * 1000) {
      status.getRange('B8').setValue('Awaiting a fresh Railway scan. Check the timestamp below.');
      return;
    }
    const coverage = ['sportland', 'ballzy'].map((retailer, index) => {
      const data = board.coverage[retailer];
      const n = key => (data[key] || 0).toLocaleString('en-GB');
      return [index ? 'Ballzy coverage' : 'Sportland coverage',
        n('catalog_products') + ' catalog entries, ' + n('products_with_market_data') +
        ' with recent market data; ' + n('exact_sizes_screened') + ' exact sizes screened, ' +
        n('exact_sizes_checked') + ' candidates checked for pickup, ' + n('exact_sizes_unknown') + ' unconfirmed.'];
    });
    const candidates = board.rows.map(row => {
      if (row.length !== 23 || !(row[5] > 0) || !row[4] || !(
        row[0] === 'LIST StockX' && row[8] > 0 || row[0] === 'LIST Alias' && row[11] > 0 ||
        row[0] === 'LIST BOTH' && row[8] > 0 && row[11] > 0)) throw new Error('Invalid opportunity');
      return row.map((value, column) => [13, 14, 15].includes(column) ? ghostTallinn(value) : ghostCell(value));
    });
    const history = board.changes.map(row => {
      if (row.length !== 6) throw new Error('Invalid inventory update');
      return row.map((value, column) => column ? ghostCell(value) : ghostTallinn(value));
    });
    ghostReplaceRows(opportunities, 23, candidates);
    ghostReplaceRows(changes, 6, history);
    status.getRange('A10:B11').setValues(coverage);
    status.getRange('B8:B9').setValues([['Railway checks every five minutes, including when Codex is closed.'], [ghostTallinn(board.at)]]);
    SpreadsheetApp.flush();
  } finally {
    lock.releaseLock();
  }
}

function ghostTallinn(value) {
  return value ? Utilities.formatDate(new Date(value), 'Europe/Tallinn', 'dd/MM/yyyy, HH:mm') : '';
}

function ghostCell(value) {
  return typeof value === 'string' && value.startsWith('=') ? "'" + value : value ?? '';
}

function ghostReplaceRows(tab, width, data) {
  const oldCount = Math.max(tab.getLastRow() - 1, 0);
  const missing = data.length + 1 - tab.getMaxRows();
  if (missing > 0) tab.insertRowsAfter(tab.getMaxRows(), missing);
  if (data.length) tab.getRange(2, 1, data.length, width).setValues(data);
  if (oldCount > data.length) tab.getRange(2 + data.length, 1, oldCount - data.length, width).clearContent();
}
