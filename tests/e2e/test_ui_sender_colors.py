"""Sender colors preserve the light palette and remain readable on every dark surface."""

from pathlib import Path

from tests.hubproc import running_hub


def test_sender_colors_follow_theme_with_aa_contrast(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        page = browser.new_page(color_scheme="light")
        try:
            page.goto(hub.url + "/ui/")
            page.wait_for_function("typeof senderEl === 'function'")
            page.evaluate(
                """() => {
                    const names = new Map();
                    for (let i = 0; names.size < 360; i++) {
                        const name = `sender-${i}`;
                        names.set(hue(name), name);
                    }
                    const fixtures = document.createElement('div');
                    fixtures.id = 'sender-fixtures';
                    for (const surface of ['bg', 'panel', 'hover', 'selected']) {
                        const panel = document.createElement('div');
                        panel.style.backgroundColor = `var(--${surface})`;
                        for (const [angle, name] of names) {
                            for (const retired of [false, true]) {
                                const sender = senderEl(name, retired);
                                sender.dataset.angle = angle;
                                panel.append(sender);
                            }
                        }
                        fixtures.append(panel);
                    }
                    document.body.append(fixtures);
                }"""
            )
            # The same elements must update when the OS theme changes, without a reload.
            for scheme in ("light", "dark", "light", "dark"):
                page.emulate_media(color_scheme=scheme)
                result = page.evaluate(
                    """() => {
                        function rgb(value) {
                            return value.match(/[\\d.]+/g).slice(0, 3).map(Number);
                        }
                        function luminance(channels) {
                            const linear = channels.map(c => {
                                c /= 255;
                                return c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4;
                            });
                            return linear[0] * .2126 + linear[1] * .7152 + linear[2] * .0722;
                        }
                        const legacy = document.createElement('span');
                        document.body.append(legacy);
                        let minimum = Infinity;
                        let legacyMatches = true;
                        let retiredMarkers = true;
                        for (const el of document.querySelectorAll('#sender-fixtures .sender')) {
                            const style = getComputedStyle(el);
                            const textStyle = getComputedStyle(el.firstElementChild);
                            const panelStyle = getComputedStyle(el.parentElement);
                            const background = rgb(panelStyle.backgroundColor);
                            const opacity = Number(textStyle.opacity);
                            const foreground = rgb(style.color).map(
                                (c, i) => c * opacity + background[i] * (1 - opacity)
                            );
                            const fg = luminance(foreground), bg = luminance(background);
                            minimum = Math.min(minimum, (Math.max(fg, bg) + .05)
                                / (Math.min(fg, bg) + .05));
                            legacy.style.color = `hsl(${el.dataset.angle} 55% 50%)`;
                            legacyMatches &&= style.color === getComputedStyle(legacy).color;
                            if (el.firstElementChild.classList.contains('retired')) {
                                legacyMatches &&= opacity === .6;
                                retiredMarkers &&=
                                    textStyle.textDecorationLine.includes('line-through')
                                    && el.textContent.endsWith('†');
                            }
                        }
                        legacy.remove();
                        return { minimum, legacyMatches, retiredMarkers,
                            count: document.querySelectorAll('#sender-fixtures .sender').length };
                    }"""
                )
                assert result["count"] == 360 * 2 * 4
                assert result["retiredMarkers"]
                if scheme == "dark":
                    assert result["minimum"] >= 4.5, result
                else:
                    assert result["legacyMatches"], result
        finally:
            page.close()
