/**
 * 零服务器 · 免插件版：在已登录的国科大 SEP 个人工作台 (https://sep.ucas.ac.cn/sepCard/card)
 * 按 F12 打开 Console（控制台），粘贴整段代码并按回车，即可直接下载标准 .ics 课表文件。
 */
(async () => {
  if (!location.hostname.includes('sep.ucas.ac.cn')) {
    alert('请先打开已登录的国科大 SEP 个人工作台 (https://sep.ucas.ac.cn/sepCard/card)');
    return;
  }
  const DAYS_AHEAD = 56;
  const ALARM_MIN = 20;
  const pad = (n) => String(n).padStart(2, '0');
  const fmt = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const esc = (s) =>
    String(s || '')
      .replace(/\\/g, '\\\\')
      .replace(/;/g, '\\;')
      .replace(/,/g, '\\,')
      .replace(/\r?\n/g, '\\n');

  const now = new Date();
  const mon = new Date(now);
  mon.setDate(now.getDate() - ((now.getDay() + 6) % 7));
  const sessions = [];
  let term = '';
  let oob = 0;

  console.log('[UCAS ICS] 开始拉取课表...');
  for (let i = 0; i < DAYS_AHEAD; i++) {
    const d = new Date(mon);
    d.setDate(mon.getDate() + i);
    const ds = fmt(d);
    const r = await fetch(`/sepCardData/schedule?scheduleDate=${ds}`, { credentials: 'include' });
    const j = await r.json();
    if (j.code !== 200 || !j.data) {
      console.error('[UCAS ICS] 登录态异常，请刷新页面后重试');
      return;
    }
    if (j.data.term) term = j.data.term;
    if (j.data.error) {
      oob++;
      if (oob >= 3) break;
      continue;
    }
    oob = 0;
    for (const c of j.data.course || []) {
      sessions.push({ ...c, date: ds, week: j.data.week });
    }
    await new Promise((r) => setTimeout(r, 80));
  }

  const dtstamp = new Date().toISOString().replace(/[-:]/g, '').replace(/\.\d+Z$/, 'Z');
  const lines = [
    'BEGIN:VCALENDAR',
    'VERSION:2.0',
    'PRODID:-//UCAS Schedule ICS//Console//CN',
    'CALSCALE:GREGORIAN',
    'METHOD:PUBLISH',
    `X-WR-CALNAME:${esc(term ? `国科大课表 (${term})` : '国科大课表')}`,
    'X-WR-TIMEZONE:Asia/Shanghai',
    'BEGIN:VTIMEZONE',
    'TZID:Asia/Shanghai',
    'BEGIN:STANDARD',
    'TZOFFSETFROM:+0800',
    'TZOFFSETTO:+0800',
    'TZNAME:CST',
    'DTSTART:19700101T000000',
    'END:STANDARD',
    'END:VTIMEZONE',
  ];

  sessions.forEach((ev, idx) => {
    const m = (ev.timeRange || '').match(/(\d{1,2}:\d{2})\s*[-–~]\s*(\d{1,2}:\d{2})/);
    if (!m) return;
    const d = ev.date.replace(/-/g, '');
    const st = m[1].padStart(5, '0').replace(':', '') + '00';
    const et = m[2].padStart(5, '0').replace(':', '') + '00';
    const loc = [ev.xq, ev.classRoomName].filter(Boolean).join(' ');
    lines.push(
      'BEGIN:VEVENT',
      `UID:ucas-console-${d}-${st}-${idx}@ucas-ics.local`,
      `DTSTAMP:${dtstamp}`,
      `DTSTART;TZID=Asia/Shanghai:${d}T${st}`,
      `DTEND;TZID=Asia/Shanghai:${d}T${et}`,
      `SUMMARY:${esc(ev.courseName)}`,
      ...(loc ? [`LOCATION:${esc(loc)}`] : []),
      `DESCRIPTION:${esc(`第 ${ev.week || '?'} 周`)}`,
      'BEGIN:VALARM',
      'ACTION:DISPLAY',
      `TRIGGER:-PT${ALARM_MIN}M`,
      `DESCRIPTION:${esc(`${ev.courseName} 即将开始（${ev.classRoomName || loc || ''}）`)}`,
      'END:VALARM',
      'END:VEVENT'
    );
  });

  lines.push('END:VCALENDAR');
  const blob = new Blob([lines.join('\r\n') + '\r\n'], { type: 'text/calendar;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `ucas-schedule-${fmt(new Date())}.ics`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
  console.log(`[UCAS ICS] 导出完成！共 ${sessions.length} 节课。`);
})();
