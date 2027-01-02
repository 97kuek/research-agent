// Slide Craft の CHECK_JS を研究発表用に抜粋。ブラウザのページ上で式を評価する。
(async () => {
  const slides = document.querySelectorAll('.deck > section.slide:not(.memo-page)');
  if (!document.querySelector('meta[name="storyboard-template"][content="lab-seminar"]') || !slides.length)
    throw new Error('lab-seminar の雛形と .deck 直下の section.slide を確認してください');
  if (slides.length !== document.querySelectorAll('.deck > section:not(.memo-page)').length)
    throw new Error('slide クラスのないページがあります');
  await document.fonts.ready;
  const noto = name => name.split(',')[0].replace(/["']/g, '').trim() === 'Noto Sans JP';
  const loaded = [...document.fonts].some(face => noto(face.family) && face.status === 'loaded');
  const out = [], sizes = new Map();
  // 図だけを差し替えるとき、呼び出し側が layoutBaseline に null（元版）か元版の配置を渡す。
  const layout = typeof layoutBaseline === 'undefined' ? null : [];
  if (layout && layoutBaseline && layoutBaseline.length !== slides.length)
    throw new Error(`ページ数が変わりました（${layoutBaseline.length} → ${slides.length}）`);
  slides.forEach((s, i) => {
    const sr = s.getBoundingClientRect(), issues = [];
    const required = s.matches('.cover') ? ['.ct .big', '.foot']
      : s.matches('.section') ? ['.st'] : ['.ttl', '.lead', '.body', '.foot'];
    for (const part of required)
      if (!s.querySelector(':scope > ' + part)) issues.push('雛形の部品がありません ' + part);
    const zoom = sr.width / s.offsetWidth || 1;
    if (layout) {
      const rect = r => [r.left - sr.left, r.top - sr.top, r.width, r.height].map(v => v / zoom);
      const frames = Array.from(s.querySelectorAll('figure.fig, img'), el => rect(el.getBoundingClientRect()));
      const lines = [], walker = document.createTreeWalker(s, NodeFilter.SHOW_TEXT);
      const range = document.createRange();
      while (walker.nextNode()) {
        const node = walker.currentNode;
        if (!node.textContent.trim()) continue;
        range.selectNodeContents(node);
        lines.push(...Array.from(range.getClientRects(), rect));
      }
      const text = s.innerText;
      const original = layoutBaseline?.[i];
      if (original) {
        const moved = (a, b) => a.length !== b.length ||
          a.some((box, j) => box.some((v, k) => Math.abs(v - b[j][k]) > 1));
        if (text !== original.text) issues.push('本文が変わりました');
        if (moved(lines, original.lines)) issues.push('文字の位置や改行が変わりました');
        if (moved(frames, original.frames)) issues.push('画像枠の位置や大きさが変わりました');
      }
      layout.push({text, lines, frames});
    }
    const ttl = s.querySelector('.ttl');
    if (!loaded || [s, ttl, s.querySelector('.big'), s.querySelector('.body')].some(
        el => el && !noto(getComputedStyle(el).fontFamily))) issues.push('Noto Sans JP の埋め込みと書体を確認');
    const title = ((ttl && ttl.innerText) || s.innerText.trim().split('\n')[0] || '').replace(/\s+/g, ' ').trim().slice(0, 40);
    const foot = s.querySelector('.foot');
    const limit = (s.querySelector('.cite') || foot)?.getBoundingClientRect().top ?? sr.bottom;
    const name = el => el.tagName.toLowerCase() + (el.className && typeof el.className === 'string' ? '.' + el.className.trim().split(/\s+/).join('.') : '');
    const lead = s.querySelector('.lead'), body = s.querySelector('.body');
    if (getComputedStyle(s).position !== 'relative' && getComputedStyle(s).position !== 'absolute') issues.push('THEME_MISSING');
    if (ttl && (getComputedStyle(ttl).fontSize !== '30px' || getComputedStyle(ttl).borderBottomStyle !== 'solid'))
      issues.push('lab-seminar の見出しと下線を確認');
    if (lead && getComputedStyle(lead).fontSize !== '22px') issues.push('要点を雛形の22pxに戻す');
    if (lead) {
      const ls = getComputedStyle(lead), lh = parseFloat(ls.lineHeight) || parseFloat(ls.fontSize) * 1.45;
      const lines = Math.round((lead.clientHeight - parseFloat(ls.paddingTop) - parseFloat(ls.paddingBottom)) / lh);
      if (lines > 2) issues.push(`メッセージが ${lines} 行（2行以内に絞るかページを分ける）`);
    }
    if (lead && body) {
      // 共通CSSは本文をメッセージの箱の下端から 18px 以上離す。style で top を指定してそれより詰まったら指摘する
      const d = (lead.getBoundingClientRect().bottom - body.getBoundingClientRect().top) / zoom;
      if (d > 1) issues.push(`メッセージが本文に ${Math.round(d)}px 重なる（メッセージを短く）`);
      else if (d > -17) issues.push(`メッセージと本文の間が ${Math.round(-d)}px しかない（本文の style の top を外す）`);
    }
    if (ttl) {
      const range = document.createRange();
      range.selectNodeContents(ttl);
      const height = range.getBoundingClientRect().height / zoom;
      if (ttl.scrollWidth > ttl.clientWidth + 2 || height > 1.4 * parseFloat(getComputedStyle(ttl).lineHeight))
        issues.push('タイトルが1行に収まらない');
    }
    let mb = 0, wb = null, mr = 0, wr = null;
    s.querySelectorAll('*').forEach(el => {
      if (foot && (el === foot || foot.contains(el))) return;
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height) return;
      const inBody = el !== body && body && body.contains(el);
      const b = r.bottom - (inBody ? limit : sr.bottom);
      if (b > mb) { mb = b; wb = el; }
      if (r.right - sr.right > mr) { mr = r.right - sr.right; wr = el; }
    });
    if (mb > 1) issues.push(`下に ${Math.round(mb)}px はみ出し（${name(wb)}「${(wb.innerText ?? wb.textContent).trim().slice(0, 20)}」）`);
    if (mr > 1) issues.push(`右に ${Math.round(mr)}px はみ出し（${name(wr)}）`);
    s.querySelectorAll('td,th,.node,.bar,.lab,.txt').forEach(el => {
      if (el.scrollWidth - el.clientWidth > 2) issues.push(`${name(el)} の中で文字があふれ「${(el.innerText ?? el.textContent).trim().slice(0, 20)}」`);
    });
    // 本文の文字の大きさ（図・ガント・ロゴ一覧などは対象外。行数の多い表 .t-sm とスケジュール表は 15px まで可）
    let small = null;
    s.querySelectorAll('*').forEach(el => {
      if (el.closest('svg, math, .gantt, .wg, .foot, .memo, .chip, .dg, .apps, .zl, .ph-img, .tag, .terms, .cite')) return;
      if (![...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())) return;
      const fs = parseFloat(getComputedStyle(el).fontSize), min = el.closest('table.t-sm, .chv, .small-ok') ? 15 : 16;
      if (fs < min && (!small || fs < small.fs)) small = {fs, t: (el.innerText ?? el.textContent).trim().slice(0, 20)};
    });
    // 色はテーマの3色まで（黒・グレー・アクセント1色）。画像とロゴ、data-color-ok を付けた要素は対象外（.deck に付けたものは数えない）
    const rgb = c => {
      const m = c.match(/rgba?\(([\d.]+),\s*([\d.]+),\s*([\d.]+)(?:,\s*([\d.]+))?/);
      return !m || (m[4] !== undefined && +m[4] < 0.15) ? null : [+m[1], +m[2], +m[3]];
    };
    const accent = rgb((() => { const p = document.createElement('i'); p.style.color = 'var(--ac)'; s.append(p); const c = getComputedStyle(p).color; p.remove(); return c; })());
    const odd = c => {
      const v = rgb(c);
      if (!v) return false;
      return Math.max(...v) - Math.min(...v) > 7 && !(accent && v.every((x, k) => Math.abs(x - accent[k]) < 3));
    };
    const odds = new Map();
    s.querySelectorAll('*').forEach(el => {
      if (el.closest('img, .foot, .logo, .logos, .apps, .code, .sb-ph, .slide [data-color-ok], defs')) return;
      const cs = getComputedStyle(el), props = [], svg = el instanceof SVGElement;
      if ([...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()) && !svg) props.push(cs.color);
      if (!svg) props.push(cs.backgroundColor);
      if (!svg) for (const e of ['Top', 'Right', 'Bottom', 'Left']) if (parseFloat(cs[`border${e}Width`]) && cs[`border${e}Style`] !== 'none') props.push(cs[`border${e}Color`]);
      if (svg && !['svg', 'g'].includes(el.localName)) props.push(cs.fill, cs.stroke);
      for (const c of props) if (odd(c) && !odds.has(c)) odds.set(c, name(el));
    });
    const drawings = s.querySelectorAll('.body svg text, .body canvas, figure.fig svg');
    if ([...drawings].some(el => !el.closest('.logo, .logos, .icon, math, mjx-container')))
      issues.push('本文の図は scientific-figures で仕上げた PNG を figure.fig 内の img に埋め込む');
    if (odds.size) issues.push(`3色以外の色：${[...odds].slice(0, 4).map(([c, e]) => `${c}（${e}）`).join('、')}`);
    // 文字サイズの種類（表紙、章扉、フッター、数式の中は数えない）
    if (!s.matches('.cover, .title-slide, .section')) s.querySelectorAll('*').forEach(el => {
      if (el.closest('.foot, math, .memo, .sb-ph, .small-ok') || ![...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())) return;
      const fs = parseFloat(getComputedStyle(el).fontSize);
      if (!sizes.has(fs)) sizes.set(fs, `p${i + 1}「${el.textContent.trim().slice(0, 12)}」`);
    });
    // スクリーンショットは1ページ1枚（ロゴやアイコンと、data-shots-ok を付けた工程図の中の画像は数えない）
    const shots = [...s.querySelectorAll('.body img')].filter(im => !im.closest('figure.fig, [data-shots-ok]') && (im.hasAttribute('data-ph') || !/\/logos?\/|\.svg(\?|$)|^data:image\/svg/.test(im.getAttribute('src') || '')) && im.getBoundingClientRect().width > 160);
    if (shots.length > 1) issues.push(`画像が ${shots.length} 枚（スクリーンショットは1ページ1枚）`);
    if (small) issues.push(`本文の文字が小さい ${small.fs}px「${small.t}」（本文は16px以上、行数の多い表は15px以上）`);
    out.push({n: i + 1, title, issues});
  });
  const drafts = document.querySelectorAll('.sb-ph, .fig-ph, [data-ph], img[src^="ph:"]').length;
  const unresolved = document.body.innerText.match(/【[^】]*】/g) || [];
  const missing = [...document.images].filter(img => !img.naturalWidth).length;
  const report = {slides: out, sizes: [...sizes.keys()], drafts, unresolved, missing};
  if (layout && !layoutBaseline) report.layout = layout;
  return report;
})()
