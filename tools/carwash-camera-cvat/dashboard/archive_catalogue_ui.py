"""Shared catalogue view for dashboard and a preview without recorder services."""

STYLE = """
.archive-catalogue {margin-top:28px;color:var(--text,#eee)}
.archive-catalogue p {line-height:1.5;color:var(--text2,#aaa)}
.archive-controls {display:flex;flex-wrap:wrap;gap:10px;align-items:end;margin:18px 0}
.archive-controls label {display:flex;flex-direction:column;gap:5px;font-size:12px;color:var(--text2,#aaa)}
.archive-controls input,.archive-controls select,.archive-controls button,.archive-pagination button {
  min-height:38px;padding:7px 10px;background:var(--bg2,#20212b);border:1px solid #414452;
  border-radius:7px;color:var(--text,#eee);font:inherit}
.archive-controls input[type=search] {width:min(320px,70vw)}
.archive-controls button,.archive-pagination button {cursor:pointer}
.archive-pagination button:disabled {opacity:.4;cursor:default}
.archive-summary {padding:12px 15px;background:var(--bg2,#20212b);border:1px solid #414452;border-radius:8px}
.archive-warning {color:#ffcf86;white-space:pre-wrap;margin:12px 0}
.archive-row {padding:15px 0;border-bottom:1px solid #353641;display:grid;grid-template-columns:minmax(0,1fr) 190px;gap:12px}
.archive-path {font-family:monospace;overflow-wrap:anywhere;font-size:13px}
.archive-row small {color:var(--text2,#aaa)}
.archive-badges {display:flex;gap:5px;flex-wrap:wrap;margin:8px 0}
.archive-badge {font-size:11px;border:1px solid #555a6e;border-radius:4px;padding:3px 6px;color:#bdcaff}
.archive-media {display:flex;gap:10px;flex-wrap:wrap;margin-top:8px;font-size:13px}
.archive-media a {color:#7ab9ff}
.archive-status {font-size:12px;line-height:1.6}
.archive-pagination {display:flex;gap:12px;align-items:center;justify-content:center;margin:18px 0}
.archive-week-scroll {overflow-x:auto}
@media(max-width:650px) {.archive-row {grid-template-columns:1fr}.archive-status {border-top:1px solid #353641;padding-top:8px}}
"""

PANEL = """
<section class="archive-catalogue" aria-labelledby="archiveTitle">
  <h3 id="archiveTitle">Все папки записей</h3>
  <p>Каталог за всё время, включая вложенные архивы и папки без meta.json. Папка — это физический фрагмент, а не обязательно отдельная машина.</p>
  <details id="archiveEvidence" class="archive-summary"><summary>Проверка цепочки обучения</summary><div id="archiveEvidenceBody">Загрузите каталог для просмотра сохранённого аудита.</div></details>
  <div class="archive-controls">
    <label>Поиск по номеру, папке, группе<input id="archiveQuery" type="search" maxlength="160" placeholder="Номер или часть названия"></label>
    <label>Бокс<select id="archiveBox"><option value="1">Бокс 1</option><option value="2">Бокс 2</option><option value="0">Все боксы</option></select></label>
    <label>Тип<select id="archiveKind"><option value="all">Все папки</option><option value="session">Записи</option><option value="container">Служебные контейнеры</option></select></label>
    <label>Признак<select id="archiveStatus"><option value="all">Все</option><option value="missing_meta">Без meta.json</option><option value="invalid_meta">Ошибка meta.json</option><option value="negative">Негатив</option><option value="retraining">Отбор для обучения</option><option value="group">В группе</option><option value="nested">Вложенный архив</option><option value="active">Запись / возможно запись</option></select></label>
    <label>С даты<input id="archiveFrom" type="date"></label><label>По дату<input id="archiveTo" type="date"></label>
    <label>Порядок<select id="archiveSort"><option value="date">Сначала новые</option><option value="size">Сначала крупные</option></select></label>
    <button type="button" onclick="loadInventory(1)">Показать</button>
  </div>
  <div id="archiveSummary" class="archive-summary" aria-live="polite">Каталог ещё не загружен.</div>
  <div id="archiveWarning" class="archive-warning" role="status"></div>
  <div id="archiveRows"></div>
  <div class="archive-pagination">
    <button type="button" id="archivePrevious" onclick="loadInventory(archivePage-1)" disabled>Назад</button>
    <span id="archivePageLabel">—</span>
    <button type="button" id="archiveNext" onclick="loadInventory(archivePage+1)" disabled>Далее</button>
  </div>
  <p><small>Размеры логические: 1 GiB = 1 073 741 824 байта. Главный размер контейнера включает вложенные записи; собственные файлы показаны ниже как «Без вложенных записей». В итогах каждый файл учтён один раз: при показе всех папок вложенные записи не прибавляются к контейнеру повторно. Обновление снимка — не чаще раза в минуту. Растущие файлы сравниваются с предыдущим снимком; отсутствие этой метки не доказывает завершение записи.</small></p>
  <p><small>«Отобрано для обучения» означает только флажок разбора. Разметка, датасет и обучение требуют отдельного подтверждения связи с исходными кадрами. Каталог ничего не удаляет.</small></p>
</section>
"""

SCRIPT = r"""
let archivePage = 1;
let archiveRequest = 0;
function archiveEscape(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function archiveSize(bytes) {
  if (bytes >= 1073741824) return (bytes/1073741824).toFixed(2) + ' GiB';
  if (bytes >= 1048576) return (bytes/1048576).toFixed(2) + ' MiB';
  if (bytes >= 1024) return (bytes/1024).toFixed(1) + ' KiB';
  return bytes + ' Б';
}
const archiveTagNames = {active:'Файлы растут',possibly_active:'Возможно, идёт запись',unfinished:'Нет завершения; активность неизвестна',missing_meta:'Без meta.json',invalid_meta:'Ошибка meta.json',negative:'Негатив',retraining:'Отобрано для обучения',group:'Группа',orphan_group:'Основная запись группы недоступна',nested:'Вложенный архив'};
function archiveRow(entry) {
  const esc = archiveEscape;
  const title = entry.kind === 'container' ? 'Служебный контейнер' : ((entry.date || '') + ' · ' + (entry.corrected_plate || entry.plate_number || 'Номер неизвестен'));
  const badges = entry.tags.map(t => '<span class="archive-badge">' + esc(archiveTagNames[t] || t) + '</span>').join('');
  const media = entry.media.map(m => '<a href="' + esc(m.url) + '" target="_blank" rel="noopener">▶ ' + esc(m.name) + '</a>');
  if (entry.record_url) media.push('<a href="' + esc(entry.record_url) + '" target="_blank" rel="noopener">Карточки этого дня</a>');
  const tree = entry.kind === 'container' ? '<br><small>С вложенными записями<br>Без вложенных записей: ' + archiveSize(entry.bytes) + '<br>Собственные файлы: ' + entry.files + '</small>' : '<br><small>Файлов: ' + entry.files + ', видео: ' + entry.video_files + '</small>';
  const group = entry.merge_group_id ? '<br><small>Группа: ' + esc(entry.merge_group_id) + (entry.merged_into ? '<br>Основная: ' + esc(entry.merged_into) : ' · основная запись') + '</small>' : '';
  return '<article class="archive-row"><div><b>' + esc(title) + '</b><div class="archive-path">Бокс ' + entry.box + ' / ' + esc(entry.path) + '</div>' + group + '<div class="archive-badges">' + badges + '</div><small>' + esc(entry.purpose) + '</small><div class="archive-media">' + media.join('') + '</div></div><div class="archive-status"><b>' + archiveSize(entry.display_bytes) + '</b>' + tree + '<br>Разметка: нет подтверждения<br>Датасет: нет подтверждения<br>Обучение: нет подтверждения<br><b>Оставить</b><br><small>' + esc(entry.retention_reason) + '</small></div></article>';
}
async function loadInventory(page) {
  const request = ++archiveRequest;
  const summary = document.getElementById('archiveSummary');
  if (!summary) return;
  summary.textContent = 'Читаю каталог папок…';
  document.getElementById('archiveWarning').textContent = '';
  document.getElementById('archivePrevious').disabled = true;
  document.getElementById('archiveNext').disabled = true;
  const params = new URLSearchParams({page:String(page || 1),page_size:'25',box:document.getElementById('archiveBox').value,q:document.getElementById('archiveQuery').value,kind:document.getElementById('archiveKind').value,status:document.getElementById('archiveStatus').value,sort:document.getElementById('archiveSort').value,from_date:document.getElementById('archiveFrom').value,to_date:document.getElementById('archiveTo').value});
  try {
    const response = await fetch('/api/recordings/inventory?' + params);
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.error || 'HTTP ' + response.status);
    }
    const data = await response.json();
    if (request !== archiveRequest) return;
    archivePage = data.page;
    const evidence = data.training_evidence;
    document.getElementById('archiveEvidenceBody').innerHTML = evidence ? '<p><b>Аудит ' + archiveEscape(evidence.checked_date) + '</b>. ' + archiveEscape(evidence.scope) + '</p><ul>' + evidence.facts.map(f => '<li>' + archiveEscape(f) + '</li>').join('') + '</ul><p><a href="' + archiveEscape(evidence.report_url) + '" target="_blank" rel="noopener" style="color:#7ab9ff">Полный отчёт и доказательства</a></p>' : '<p>Для выбранного источника подтверждённый датированный аудит не подключён. Этапы обучения остаются неизвестными.</p>';
    const sizeNote = data.matched_size_basis === 'container_tree' ? ' с вложенными записями' : ' без двойного счёта';
    summary.textContent = 'Всего: ' + data.summary.sessions + ' папок записей (вложенных: ' + data.summary.nested + '), ' + data.summary.containers + ' служебных контейнеров · ' + archiveSize(data.summary.bytes) + '. По фильтру: ' + data.matched + ' · ' + archiveSize(data.matched_bytes) + sizeNote + '. Снимок: ' + new Date(data.scanned_at).toLocaleString('ru-RU') + '.';
    const warnings = [];
    if (data.db_warning) warnings.push(data.db_warning + ': сведения об объединении и ручных отметках могут быть неполными.');
    if (data.error_count) warnings.push('Не удалось прочитать: ' + data.error_count + '. ' + data.errors.map(e => 'Бокс ' + e.box + '/' + e.path + ' (' + e.reason + ')').join('; '));
    if (data.skipped_count) warnings.push('Пропущены ссылки / junction: ' + data.skipped_count + '. ' + data.skipped.map(e => 'Бокс ' + e.box + '/' + e.path).join('; '));
    if (data.summary.root_bytes) warnings.push('Файлы непосредственно в корне бокса: ' + archiveSize(data.summary.root_bytes) + '; включены в общий объём, не являются папками записей.');
    document.getElementById('archiveWarning').textContent = warnings.join('\n');
    document.getElementById('archiveRows').innerHTML = data.entries.length ? data.entries.map(archiveRow).join('') : '<p>По этим условиям папок нет.</p>';
    document.getElementById('archivePageLabel').textContent = data.page + ' / ' + data.pages;
    document.getElementById('archivePrevious').disabled = data.page <= 1;
    document.getElementById('archiveNext').disabled = data.page >= data.pages;
  } catch (error) {
    if (request !== archiveRequest) return;
    summary.textContent = 'Каталог не загружен.';
    document.getElementById('archiveWarning').textContent = error.message;
    document.getElementById('archiveRows').textContent = '';
    document.getElementById('archivePageLabel').textContent = '—';
  }
}
document.getElementById('archiveQuery')?.addEventListener('keydown', event => {if (event.key === 'Enter') loadInventory(1);});
"""


def decorate_archive_page(html):
    return (html.replace("</style>", STYLE + "</style>", 1)
            .replace("<!-- recording-inventory -->", PANEL, 1)
            .replace("</body>", "<script>" + SCRIPT + "</script></body>", 1))


def preview_page():
    return ("<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>Архив и место — проверка копии</title><style>"
            "body{background:#111218;color:#eee;font:15px system-ui;margin:20px auto;padding:0 20px;max-width:1200px}"
            + STYLE + "</style></head><body><h2>Архив и место</h2>"
            "<p>Проверка каталога: только чтение. Камеры и служебные процессы здесь не запускаются.</p>"
            + PANEL + "<script>" + SCRIPT + "\nloadInventory(1);</script></body></html>")
