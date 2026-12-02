'use strict';

const $ = id => document.getElementById(id);
const form = $('firecrawl-form');
const operation = $('operation');
const format = $('format');
const submit = $('submit');
const status = $('result-status');
let ready = false;
let running = false;

function updateFields() {
  const hasFormats = operation.value !== 'map';
  $('format-label').hidden = !hasFormats;
  $('limit-label').hidden = !['map', 'crawl'].includes(operation.value);
  $('pdf-label').hidden = !hasFormats || format.value !== 'pdf';
  $('ai-label').hidden = !hasFormats || format.value !== 'json';
  $('ai-consent').required = !$('ai-label').hidden;
  submit.disabled = running || !ready || !$('consent').checked ||
    ($('ai-consent').required && !$('ai-consent').checked);
}

form.addEventListener('change', updateFields);
fetch('/api/firecrawl', { cache: 'no-store' }).then(async response => {
  if (!response.ok) throw new Error('配置读取失败');
  const config = await response.json();
  ready = config.status === 'ok';
  $('firecrawl-config').textContent =
    '配置状态 · ' + config.status + (config.deployment ? ' · ' + config.deployment : '');
  format.querySelector('[value="json"]').disabled = !config.structured_json;
  $('limit').max = config.max_pages_per_job ?? 1;
  $('pdf-pages').max = $('limit').max;
  updateFields();
}).catch(() => {
  $('firecrawl-config').textContent = '配置读取失败';
});

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (submit.disabled) return;
  const mode = operation.value === 'map' ? '' : format.value;
  const payload = {
    operation: operation.value,
    urls: $('urls').value.split(/\r?\n/).map(url => url.trim()).filter(Boolean),
    purpose: $('purpose').value.trim(),
    authorized: $('consent').checked,
    include_html: mode === 'html',
    structured_json: mode === 'json',
    ai_authorized: mode === 'json' && $('ai-consent').checked,
    limit: $('limit-label').hidden ? 1 : Number($('limit').value),
    pdf_max_pages: mode === 'pdf' ? Number($('pdf-pages').value) : null,
  };
  running = true;
  updateFields();
  status.textContent = '采集中…';
  for (const id of ['result-markdown', 'result-json', 'result-evidence']) {
    $(id).textContent = '';
  }
  try {
    const response = await fetch('/api/firecrawl', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const envelope = await response.json();
    const result = envelope.result;
    if (!result) {
      status.textContent = envelope.status || '请求失败';
      return;
    }
    const data = result.data;
    status.textContent = result.status + ' · ' + envelope.elapsed_ms +
      ' ms · ' + data.usage.requests + ' 次 API 请求';
    $('result-markdown').textContent = data.pages
      .map(page => page.markdown || '').filter(Boolean).join('\n\n');
    $('result-json').textContent = JSON.stringify({ data, issues: result.issues }, null, 2);
    $('result-evidence').textContent = JSON.stringify(result.evidence, null, 2);
  } catch {
    status.textContent = '请求失败';
  } finally {
    running = false;
    updateFields();
  }
});
