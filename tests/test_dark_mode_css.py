import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _parse_rules(css_text: str):
    css_text = re.sub(r'/\*.*?\*/', '', css_text, flags=re.S)
    rules = []
    i = 0
    n = len(css_text)
    while i < n:
        m = re.search(r'([^{}]+)\{', css_text[i:])
        if not m:
            break
        sel = m.group(1).strip()
        start = i + m.end()
        depth = 1
        j = start
        while j < n and depth > 0:
            if css_text[j] == '{':
                depth += 1
            elif css_text[j] == '}':
                depth -= 1
            j += 1
        body = css_text[start:j - 1]
        if sel.startswith('@media') or sel.startswith('@supports'):
            rules.extend(_parse_rules(body))
        elif not sel.startswith('@'):
            decls = {}
            for part in body.split(';'):
                if ':' in part:
                    k, v = part.split(':', 1)
                    decls[k.strip().lower()] = v.strip()
            for s in sel.split(','):
                s = re.sub(r'\s+', ' ', s.strip())
                if s:
                    rules.append((s, decls))
        i = j
    return rules


def _norm_sel(s: str) -> str:
    s = re.sub(r'\[data-theme=["\']dark["\']\]\s*', '', s)
    s = re.sub(r'\s*>\s*', '>', s)
    s = re.sub(r'=["\']([^"\']+)["\']', r'=\1', s)
    return re.sub(r'\s+', ' ', s).strip()


class TestDarkModeCSS(unittest.TestCase):
    def test_balanced_braces_in_modified_css(self):
        for rel in ('static/console-polish.css', 'static/dashboard.css'):
            text = (ROOT / rel).read_text(encoding='utf-8')
            self.assertEqual(text.count('{'), text.count('}'), f'Unbalanced braces in {rel}')

    def test_critical_dark_mode_selectors_present(self):
        polish = (ROOT / 'static/console-polish.css').read_text(encoding='utf-8')
        dash = (ROOT / 'static/dashboard.css').read_text(encoding='utf-8')
        combined = polish + '\n' + dash
        rules = _parse_rules(combined)
        dark_map = {}
        for sel, decls in rules:
            if '[data-theme="dark"]' in sel or "[data-theme='dark']" in sel:
                ns = _norm_sel(sel)
                dark_map.setdefault(ns, {}).update(decls)

        required_color = [
            '.dock .shortcuts a.sc-card',
            '.dock .shortcuts a.sc-card b',
            '.dock .shortcuts a.sc-card small',
            '.dock .tiles a strong',
            '#fleet .fleet-row button',
            '#fleet .fleet-stats strong',
            '.meter-name',
            '.resource output',
            '#ranges button',
            '#ranges button[aria-pressed=true]',
            '#host-alerts> *'.replace('> ', '>'),
            '.im-name b',
            '.coverage strong',
            '.protect-grid header strong',
            '.vol-mount code',
            'dialog',
        ]
        for sel in required_color:
            ns = _norm_sel(sel)
            self.assertIn(ns, dark_map, f'Missing dark-mode rule for {sel}')
            self.assertIn('color', dark_map[ns], f'Missing dark-mode color for {sel}')

        required_bg = [
            '.dock .shortcuts a.sc-card',
            '#resources-grid section',
            '#fleet .fleet-row button',
            '#fleet .fleet-stats button:not([aria-pressed=true])',
            '#ranges',
            '#ranges button[aria-pressed=true]',
            '#host-alerts>*',
            '.im-summary>div',
            '#library .im-row',
            '.space-hero',
            '.coverage button',
            '.protect-grid article',
            '.volume-list article:not([hidden])',
            '.bench-header',
            '.project-detail .detail-panel',
            'dialog',
        ]
        for sel in required_bg:
            ns = _norm_sel(sel)
            self.assertIn(ns, dark_map, f'Missing dark-mode rule for {sel}')
            has_bg = 'background' in dark_map[ns] or 'background-color' in dark_map[ns]
            self.assertTrue(has_bg, f'Missing dark-mode background for {sel}')

    def test_no_unexplained_dark_text_on_dark_cards(self):
        # Verify no [data-theme="dark"] rule accidentally sets dark text (#0..#5) on dark backgrounds
        for rel in ('static/console-polish.css', 'static/dashboard.css'):
            rules = _parse_rules((ROOT / rel).read_text(encoding='utf-8'))
            for sel, decls in rules:
                if 'data-theme' not in sel:
                    continue
                col = decls.get('color', '').lower()
                m = re.search(r'#([0-9a-f]{6})\b', col)
                if m:
                    h = m.group(1)
                    lum = 0.299 * int(h[0:2], 16) + 0.587 * int(h[2:4], 16) + 0.114 * int(h[4:6], 16)
                    self.assertGreater(lum, 110, f'Dark text {col} inside dark-mode selector {sel} in {rel}')


if __name__ == '__main__':
    unittest.main()
