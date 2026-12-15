// ==UserScript==
// @name         国科大 SEP 课表与考试一键导出 .ics
// @namespace    https://github.com/ucas-schedule-ics
// @version      1.0.0
// @description  零服务器！在国科大 SEP 个人工作台一键导出本学期课表 + 期末考试安排为标准 RFC 5545 .ics 日历文件（含东八区时区与考前双提醒）。
// @author       UCAS Schedule ICS Contributors
// @license      MIT
// @match        https://sep.ucas.ac.cn/sepCard/card*
// @match        https://sep.ucas.ac.cn/portal/site*
// @grant        GM_xmlhttpRequest
// @connect      sep.ucas.ac.cn
// @connect      jwxk.ucas.ac.cn
// @run-at       document-idle
// ==/UserScript==

(function () {
  'use strict';

  const DAYS_AHEAD = 56; // 导出未来 8 周（到学期结束自动提前停止）
  const CLASS_ALARM_MIN = 20;

  function pad(n) {
    return String(n).padStart(2, '0');
  }

  function fmtDate(d) {
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  }

  function icsEscape(s) {
    return String(s || '')
      .replace(/\\/g, '\\\\')
      .replace(/;/g, '\\;')
      .replace(/,/g, '\\,')
      .replace(/\r?\n/g, '\\n');
  }

  function foldLine(line) {
    const enc = new TextEncoder();
    if (enc.encode(line).length <= 75) return line;
    const out = [];
    let cur = '';
    for (const ch of line) {
      if (enc.encode(cur + ch).length > 75) {
        out.push(cur);
        cur = ' ' + ch;
      } else {
        cur += ch;
      }
    }
    if (cur) out.push(cur);
    return out.join('\r\n');
  }

  function simpleHash(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(16).padStart(8, '0');
  }

  function gmGet(url) {
    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method: 'GET',
        url,
        withCredentials: true,
        onload: (res) => resolve(res),
        onerror: (err) => reject(err),
      });
    });
  }

  function sleep(ms) {
    return new Promise((r) => setTimeout(r, ms));
  }

  async function fetchClasses(setStatus) {
    const now = new Date();
    const mon = new Date(now);
    mon.setDate(now.getDate() - ((now.getDay() + 6) % 7));
    const sessions = [];
    let term = '';
    let oob = 0;

    for (let i = 0; i < DAYS_AHEAD; i++) {
      const d = new Date(mon);
      d.setDate(mon.getDate() + i);
      const ds = fmtDate(d);
      setStatus(`拉取课表 (${i + 1}/${DAYS_AHEAD}): ${ds}`);
      const r = await fetch(`/sepCardData/schedule?scheduleDate=${ds}`, { credentials: 'include' });
      const j = await r.json();
      if (j.code !== 200 || !j.data) {
        throw new Error('SEP 登录态异常，请刷新页面重新登录');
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
      await sleep(80);
    }
    return { term, sessions };
  }

  async function fetchExams(setStatus) {
    const exams = [];
    try {
      setStatus('正在通过 SSO 连接选课系统查询考试...');
      await gmGet('https://sep.ucas.ac.cn/portal/site/226/821');
      const listRes = await gmGet('https://jwxk.ucas.ac.cn/courseManage/selectedCourse');
      if (listRes.status !== 200) return exams;

      const doc = new DOMParser().parseFromString(listRes.responseText, 'text/html');
      const courses = [];
      const seen = new Set();
      doc.querySelectorAll('table tbody tr').forEach((tr) => {
        const a = tr.querySelector('a[href*="/course/examtime/"]');
        if (!a) return;
        const m = (a.getAttribute('href') || '').match(/\/course\/examtime\/(\d+)/);
        if (!m || seen.has(m[1])) return;
        seen.add(m[1]);
        const tds = tr.querySelectorAll('td');
        courses.push({
          courseId: m[1],
          courseCode: tds[1] ? tds[1].textContent.trim() : '',
          courseName: tds[2] ? tds[2].textContent.trim() : '',
        });
      });

      for (let i = 0; i < courses.length; i++) {
        const c = courses[i];
        setStatus(`查询考试 (${i + 1}/${courses.length}): ${c.courseName}`);
        await sleep(150);
        const exRes = await gmGet(`https://jwxk.ucas.ac.cn/course/examtime/${c.courseId}`);
        if (exRes.status !== 200) continue;
        const edoc = new DOMParser().parseFromString(exRes.responseText, 'text/html');
        let loc = '', startRaw = '', endRaw = '';
        edoc.querySelectorAll('table tr').forEach((tr) => {
          const th = tr.querySelector('th');
          const td = tr.querySelector('td');
          if (!th || !td) return;
          const k = th.textContent.trim();
          const v = td.textContent.trim();
          if (k.includes('考试地点')) loc = v;
          else if (k.includes('开始时间')) startRaw = v;
          else if (k.includes('结束时间')) endRaw = v;
        });
        const ms = startRaw.match(/(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})/);
        const me = endRaw.match(/(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})/);
        if (ms && me) {
          exams.push({
            ...c,
            examDate: ms[1],
            startTime: ms[2].padStart(5, '0'),
            endTime: me[2].padStart(5, '0'),
            location: loc,
          });
        }
      }
    } catch (e) {
      console.warn('[UCAS ICS] Exam fetch skipped:', e);
    }
    return exams;
  }

  function buildICS(term, sessions, exams) {
    const dtstamp = new Date().toISOString().replace(/[-:]/g, '').replace(/\.\d+Z$/, 'Z');
    const calName = term ? `国科大课表与考试 (${term})` : '国科大课表与考试';
    const lines = [
      'BEGIN:VCALENDAR',
      'VERSION:2.0',
      'PRODID:-//UCAS Schedule ICS//UserScript//CN',
      'CALSCALE:GREGORIAN',
      'METHOD:PUBLISH',
      `X-WR-CALNAME:${icsEscape(calName)}`,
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

    for (const ev of sessions) {
      const m = (ev.timeRange || '').match(/(\d{1,2}:\d{2})\s*[-–~]\s*(\d{1,2}:\d{2})/);
      if (!m) continue;
      const d = ev.date.replace(/-/g, '');
      const st = m[1].padStart(5, '0').replace(':', '') + '00';
      const et = m[2].padStart(5, '0').replace(':', '') + '00';
      const loc = [ev.xq, ev.classRoomName].filter(Boolean).join(' ');
      const uid = `ucas-sep-${simpleHash(`${ev.date}|${ev.courseName}|${st}`)}@ucas-ics.local`;
      lines.push(
        'BEGIN:VEVENT',
        `UID:${uid}`,
        `DTSTAMP:${dtstamp}`,
        `DTSTART;TZID=Asia/Shanghai:${d}T${st}`,
        `DTEND;TZID=Asia/Shanghai:${d}T${et}`,
        `SUMMARY:${icsEscape(ev.courseName)}`,
        ...(loc ? [`LOCATION:${icsEscape(loc)}`] : []),
        `DESCRIPTION:${icsEscape(`第 ${ev.week || '?'} 周\n来源：SEP 油猴脚本本地导出`)}`,
        ...(CLASS_ALARM_MIN > 0
          ? [
              'BEGIN:VALARM',
              'ACTION:DISPLAY',
              `TRIGGER:-PT${CLASS_ALARM_MIN}M`,
              `DESCRIPTION:${icsEscape(`${ev.courseName} 即将开始（${ev.classRoomName || loc || '见详情'}）`)}`,
              'END:VALARM',
            ]
          : []),
        'END:VEVENT'
      );
    }

    for (const ex of exams) {
      const d = ex.examDate.replace(/-/g, '');
      const st = ex.startTime.replace(':', '') + '00';
      const et = ex.endTime.replace(':', '') + '00';
      lines.push(
        'BEGIN:VEVENT',
        `UID:ucas-exam-${ex.courseId}@ucas-ics.local`,
        `DTSTAMP:${dtstamp}`,
        `DTSTART;TZID=Asia/Shanghai:${d}T${st}`,
        `DTEND;TZID=Asia/Shanghai:${d}T${et}`,
        `SUMMARY:${icsEscape(`📝 [考试] ${ex.courseName}`)}`,
        'CATEGORIES:考试',
        ...(ex.location ? [`LOCATION:${icsEscape(ex.location)}`] : []),
        `DESCRIPTION:${icsEscape(`课程代码：${ex.courseCode}\n考场地点：${ex.location}\n来源：国科大选课系统`)}`,
        'BEGIN:VALARM',
        'ACTION:DISPLAY',
        'TRIGGER:-P1D',
        `DESCRIPTION:${icsEscape(`明天考试：${ex.courseName}（${ex.startTime} · ${ex.location || '待定'}）`)}`,
        'END:VALARM',
        'BEGIN:VALARM',
        'ACTION:DISPLAY',
        'TRIGGER:-PT60M',
        `DESCRIPTION:${icsEscape(`1小时后考试：${ex.courseName}（${ex.location || '见详情'}）`)}`,
        'END:VALARM',
        'END:VEVENT'
      );
    }

    lines.push('END:VCALENDAR');
    return lines.map(foldLine).join('\r\n') + '\r\n';
  }

  function downloadICS(filename, text) {
    const blob = new Blob([text], { type: 'text/calendar;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  }

  function mountButton() {
    if (document.getElementById('ucas-ics-export-btn')) return;
    const btn = document.createElement('button');
    btn.id = 'ucas-ics-export-btn';
    btn.textContent = '📅 导出课表+考试 .ics';
    Object.assign(btn.style, {
      position: 'fixed',
      right: '20px',
      bottom: '24px',
      zIndex: '999999',
      padding: '11px 16px',
      borderRadius: '999px',
      border: 'none',
      background: 'linear-gradient(135deg, #4f6bed, #7c3aed)',
      color: '#fff',
      fontSize: '13.5px',
      fontWeight: '700',
      cursor: 'pointer',
      boxShadow: '0 6px 20px rgba(79,107,237,0.38)',
      fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif',
    });

    btn.addEventListener('click', async () => {
      if (btn.disabled) return;
      btn.disabled = true;
      const setStatus = (txt) => {
        btn.textContent = txt;
      };
      try {
        const { term, sessions } = await fetchClasses(setStatus);
        const exams = await fetchExams(setStatus);
        const ics = buildICS(term, sessions, exams);
        downloadICS(`ucas-schedule-${fmtDate(new Date())}.ics`, ics);
        btn.style.background = 'linear-gradient(135deg, #10b981, #059669)';
        setStatus(`✓ 已导出 ${sessions.length} 节课 + ${exams.length} 场考试`);
      } catch (err) {
        btn.style.background = '#dc2626';
        setStatus(`导出失败：${err.message || err}`);
      } finally {
        setTimeout(() => {
          btn.disabled = false;
          btn.style.background = 'linear-gradient(135deg, #4f6bed, #7c3aed)';
          btn.textContent = '📅 导出课表+考试 .ics';
        }, 5000);
      }
    });

    document.body.appendChild(btn);
  }

  mountButton();
})();
