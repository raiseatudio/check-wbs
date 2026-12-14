import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_wbs
from check_wbs import fetch_sheet_docs, parse_commit_message, rows_to_csv
from localize_text import (
    apply_translations,
    checked_mapping,
    choose_source,
    collect_sheet_rows,
    draft_translation,
    match_rows,
    match_strings,
    max_paragraph,
    output_filename,
    parse_localize_message,
    parse_model_json,
    render_report,
    resolve_jobs,
    specifies_line_break,
    validate_translation,
    MatchResult,
)


URL = (
    "https://docs.google.com/spreadsheets/d/1BAP3r1BWB74RhjSjbtPHsaBW2f8dJ6xmmsjFE1Yu1lI"
    "/edit?gid=870888970#gid=870888970"
)


class ParseLocalizeTest(unittest.TestCase):
    def test_example_commit(self):
        request = parse_localize_message(f"[localize-pt] localize: {URL}")
        self.assertEqual(request.lang, "pt")
        self.assertEqual(request.error, "")
        self.assertEqual(request.link.spreadsheet_id, "1BAP3r1BWB74RhjSjbtPHsaBW2f8dJ6xmmsjFE1Yu1lI")
        self.assertEqual(request.link.gid, "870888970")

    def test_marker_case_is_lowered(self):
        request = parse_localize_message(f"[Localize-PT] localize: {URL}")
        self.assertEqual(request.lang, "pt")

    def test_missing_url(self):
        request = parse_localize_message("[localize-pt] cập nhật text")
        self.assertEqual(request.lang, "pt")
        self.assertIsNone(request.link)
        self.assertIn("localize:", request.error)

    def test_two_markers(self):
        message = f"[localize-pt] localize: {URL}\n[localize-vi] localize: {URL}"
        request = parse_localize_message(message)
        self.assertIn("hơn một", request.error)

    def test_check_command_is_not_localize(self):
        request = parse_localize_message("[check-wbs] wbs: https://docs.google.com/spreadsheets/d/abc/edit")
        self.assertEqual(request.lang, "")
        self.assertFalse(parse_commit_message(f"[localize-pt] localize: {URL}").requested)

    def test_choose_source_prefers_lang_file_and_skips_output(self):
        chosen, error = choose_source(["game/LangEn2989.json", "game/Lang-PT.json", "package.json"])
        self.assertEqual(error, "")
        self.assertEqual(chosen, "game/LangEn2989.json")

    def test_choose_source_rejects_many_files(self):
        _chosen, error = choose_source(["LangEn.json", "LangVi.json"])
        self.assertIn("hơn một", error)

    def test_choose_source_rejects_output_only(self):
        _chosen, error = choose_source(["Lang-PT.json", "package.json"])
        self.assertIn("JSON gốc", error)

    def test_output_filename_uses_uppercase_code(self):
        self.assertEqual(output_filename("pt"), "Lang-PT.json")
        self.assertEqual(output_filename("zh-cn"), "Lang-ZH-CN.json")

    def test_fetch_reads_every_tab_even_when_url_has_gid(self):
        import urllib.parse

        link = parse_localize_message(
            "[localize-pt] localize: https://docs.google.com/spreadsheets/d/sheetId123/edit#gid=1217990677"
        )
        seen: list[str] = []

        class FakeBody:
            def __init__(self, payload):
                self.payload = payload

            def read(self):
                return json.dumps(self.payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return False

        def fake_urlopen(request, timeout=60):
            seen.append(request.full_url)
            if "/values/" in request.full_url:
                return FakeBody({"values": [["EN", "PT"], ["Hello", "Olá"]]})
            return FakeBody(
                {
                    "properties": {"title": "[2989_TR] Localization_All"},
                    "sheets": [
                        {"properties": {"sheetId": 1217990677, "title": "Common"}},
                        {"properties": {"sheetId": 99, "title": "Taiko Rabbit_Base"}},
                    ],
                }
            )

        original = check_wbs.urllib.request.urlopen
        check_wbs.urllib.request.urlopen = fake_urlopen
        try:
            bundle = fetch_sheet_docs("access-token", link.link, "localize", all_tabs=True)
        finally:
            check_wbs.urllib.request.urlopen = original
        self.assertEqual([doc.name for doc in bundle.docs], ["Common", "Taiko Rabbit_Base"])
        joined = urllib.parse.unquote(" ".join(seen))
        self.assertIn("Common", joined)
        self.assertIn("Taiko Rabbit_Base", joined)


class MatchAndBreakTest(unittest.TestCase):
    def test_max_paragraph_uses_the_longest_source_line(self):
        self.assertEqual(max_paragraph("Insufficient balance,\nplease top up to continue."), 26)
        self.assertEqual(max_paragraph("MAX"), 3)

    def test_break_signals(self):
        self.assertTrue(specifies_line_break("a\\nb", ""))
        self.assertTrue(specifies_line_break("a\nb", ""))
        self.assertFalse(specifies_line_break("hello", ""))
        self.assertTrue(specifies_line_break("hello", "xuống hàng sau hello"))

    def test_exact_nested_and_flat_match(self):
        tree = {
            "NO_MONEY": "Insufficient balance,\nplease top up to continue.",
            "TEXT_MAX": "MAX",
            "txtPromotion": {"oneTime": "You get {round} at {value}"},
        }
        rows = [
            ["key", "localizeTextEN", "localizeTextPT", "note"],
            ["1", "Insufficient balance,\nplease top up to continue.", "Saldo\\ninsuficiente", ""],
            ["2", "You get {round} at {value}", "Você ganha {rodadas} em {valor}", ""],
            ["3", "Only on sheet", "Só na folha", ""],
        ]
        result = match_strings(tree, rows, "pt")
        self.assertEqual(
            [job["path"] for job in result.jobs],
            [["NO_MONEY"], ["txtPromotion", "oneTime"]],
        )
        self.assertEqual(result.jobs[0]["maxParagraph"], 26)
        self.assertTrue(result.jobs[0]["specifiesLineBreak"])
        self.assertFalse(result.jobs[1]["specifiesLineBreak"])
        self.assertEqual(result.missed, ["TEXT_MAX"])
        self.assertIn("Only on sheet", result.unused[0])

    def test_common_sheet_uses_en_and_pt_columns(self):
        rows = [
            ["No.", "Image", "Screen", "Type", "EN", "PT"],
            [
                "1",
                "",
                "",
                "Text",
                "Insufficient balance, please top up to continue.",
                "Saldo insuficiente, recarregue para continuar.",
            ],
        ]
        result = match_strings(
            {"NO_MONEY": "Insufficient balance,\nplease top up to continue."},
            rows,
            "pt",
        )
        self.assertEqual(result.jobs[0]["path"], ["NO_MONEY"])
        self.assertEqual(
            result.jobs[0]["translation"],
            "Saldo insuficiente, recarregue para continuar.",
        )

    def test_taiko_tab_replaces_tooltip_split_by_newline(self):
        common = [
            ["No.", "Image", "Screen", "Type", "EN", "PT"],
            [
                "1",
                "",
                "",
                "Text",
                "Insufficient balance, please top up to continue.",
                "Saldo insuficiente.",
            ],
        ]
        taiko = [
            ["#", "Image", "Screen", "Type", "EN", "", "PT", ""],
            ["#", "", "", "", "Text", "Notes", "Text", "Notes"],
            [
                "49",
                "",
                "Popup Interactive Tutorial (Auto Mode)",
                "Text",
                "Select the number of\nautoplay rounds",
                "",
                "Selecione o número de rodadas do jogo automático",
                "",
            ],
        ]
        table, skipped = collect_sheet_rows(
            [("Common", common), ("Taiko Rabbit_Base", taiko), ("Changelog", [["Ngày", "Nội dung"]])],
            "pt",
        )
        self.assertEqual(skipped, ["Changelog"])
        result = match_rows(
            {
                "AUTO_PLAY_TUTORIAL": {
                    "txt_SelectRound_Tooltip": "Select the number of\nautoplay rounds",
                }
            },
            table,
        )
        self.assertEqual(
            result.jobs[0]["path"],
            ["AUTO_PLAY_TUTORIAL", "txt_SelectRound_Tooltip"],
        )
        self.assertEqual(
            result.jobs[0]["translation"],
            "Selecione o número de rodadas do jogo automático",
        )

    def test_placeholder_names_match_promotion_text(self):
        source = (
            "Congratulations!\nYou get {round} times for\n"
            "playing freely at {value}!!\nLet's play"
        )
        daily = (
            "Congratulations!\nYou get {round} times\n"
            "free plays daily at {value}!!\nLet's play"
        )
        sheet_en = (
            "Congratulation!\nYou get {x} times for \n"
            "playing freely at {x}!!\nLet's play"
        )
        pt = "Parabéns!\nVocê ganha {x} vezes\ngrátis em {x}!!\nVamos jogar"
        result = match_strings(
            {"txtPromotion": {"oneTime": source, "daily": daily}},
            [["EN", "PT"], [sheet_en, pt]],
            "pt",
        )
        self.assertEqual([job["path"] for job in result.jobs], [["txtPromotion", "oneTime"]])
        self.assertEqual(result.jobs[0]["translation"], pt)
        self.assertEqual(result.missed, ["txtPromotion.daily"])
        text, needs_model = draft_translation(source, pt, "")
        self.assertFalse(needs_model)
        self.assertEqual(
            text,
            "Parabéns!\nVocê ganha {round} vezes\ngrátis em {value}!!\nVamos jogar",
        )

    def test_content_match_ignores_color_space_and_end_marks(self):
        confirm = (
            "Confirm auto cash out at\n"
            "<color=bc0b36>{multiplier}</color> multiplier for<color=bc0b36> {round}</color>\n"
            "rounds with<color=bc0b36> {value}</color> bet."
        )
        result = match_strings(
            {
                "CONFIRM_POWER_MODE": confirm,
                "NETWORK_WARNING": "Unstable connection.\nPlease try again later",
            },
            [
                ["EN", "PT"],
                [
                    "Unstable connection. Please try again later!",
                    "Conexão instável. Por favor, tente novamente.",
                ],
                [
                    "Confirm auto cash out at\n{x} multiplier for\n{x} rounds with {x} bet.",
                    "Confirmar saque automático com o\nmultiplicador de {x} por\n{x} rodadas com aposta de {x}.",
                ],
            ],
            "pt",
        )
        by_path = {tuple(job["path"]): job for job in result.jobs}
        self.assertEqual(result.missed, [])
        self.assertEqual(
            by_path[("NETWORK_WARNING",)]["translation"],
            "Conexão instável. Por favor, tente novamente.",
        )
        text, _needs_model = draft_translation(
            confirm, by_path[("CONFIRM_POWER_MODE",)]["translation"], ""
        )
        self.assertIn("<color=bc0b36>{multiplier}</color>", text)
        self.assertIn("<color=bc0b36>{round}</color>", text)
        self.assertIn("<color=bc0b36>{value}</color>", text)
        self.assertIn("Confirmar saque automático", text)

    def test_trailing_punctuation_still_matches_network_warning(self):
        result = match_strings(
            {"NETWORK_WARNING": "Unstable connection.\nPlease try again later"},
            [
                ["EN", "PT"],
                [
                    "Unstable connection. Please try again later!",
                    "Conexão instável. Por favor, tente novamente.",
                ],
                ["Data sync error. Please try again later.", "Erro de sincronização."],
            ],
            "pt",
        )
        self.assertEqual(result.jobs[0]["path"], ["NETWORK_WARNING"])
        self.assertEqual(
            result.jobs[0]["translation"],
            "Conexão instável. Por favor, tente novamente.",
        )
        self.assertIn("Data sync error", result.unused[0])

    def test_flat_match_when_sheet_has_no_break(self):
        rows = [["localizeTextEN", "PT"], ["Hello, world", "Olá, mundo"]]
        result = match_strings({"A": "Hello,\nworld"}, rows, "pt")
        self.assertEqual(result.jobs[0]["translation"], "Olá, mundo")

    def test_conflict_blank_and_same_translation(self):
        conflict = match_strings(
            {"A": "Hello"},
            [["localizeTextEN", "localizeTextPT"], ["Hello", "Olá"], ["Hello", "Oi"]],
            "pt",
        )
        self.assertEqual(conflict.jobs, [])
        self.assertEqual(conflict.conflicts, ["A"])
        blank = match_strings(
            {"A": "Hello"},
            [["localizeTextEN", "localizeTextPT"], ["Hello", "  "]],
            "pt",
        )
        self.assertEqual(blank.blanks, ["A"])
        same = match_strings(
            {"A": "Hello"},
            [["localizeTextEN", "localizeTextPT"], ["Hello", "Olá"], ["Hello", "Olá"]],
            "pt",
        )
        self.assertEqual(same.jobs[0]["translation"], "Olá")

    def test_title_row_and_missing_column(self):
        result = match_strings(
            {"A": "Hello"},
            [["Text localize"], ["localizeTextEN", "localizeTextPT"], ["Hello", "Olá"]],
            "pt",
        )
        self.assertEqual(result.jobs[0]["translation"], "Olá")
        with self.assertRaises(ValueError):
            match_strings({"A": "Hello"}, [["foo", "bar"]], "pt")

    def test_csv_roundtrip_keeps_breaks(self):
        raw = [["localizeTextEN", "localizeTextPT"], ["Line one\nLine two", "Um\\nDois"]]
        parsed = list(__import__("csv").reader(__import__("io").StringIO(rows_to_csv(raw))))
        result = match_strings({"K": "Line one\nLine two"}, parsed, "pt")
        self.assertTrue(result.jobs[0]["specifiesLineBreak"])
        self.assertIn("\n", result.jobs[0]["translation"])


class DraftTest(unittest.TestCase):
    def test_keeps_explicit_breaks_and_renames_params_in_order(self):
        source = "You get {round} times for free,\nat {value} today please"
        text, needs_model = draft_translation(source, "Você ganha {rodadas}\\nem {valor}", "")
        self.assertFalse(needs_model)
        self.assertEqual(text, "Você ganha {round}\nem {value}")

    def test_follows_source_lines_when_translation_has_no_break(self):
        text, needs_model = draft_translation("Hello,\nworld", "Olá mundo", "")
        self.assertFalse(needs_model)
        self.assertEqual(text, "Olá\nmundo")

    def test_reflow_when_a_line_exceeds_max_paragraph(self):
        text, needs_model = draft_translation("Hello", "Olá mundo aqui", "")
        self.assertTrue(needs_model)
        self.assertEqual(text, "Olá\nmundo\naqui")
        self.assertFalse(validate_translation("Hello", text, 5))

    def test_different_param_count_needs_the_model(self):
        text, needs_model = draft_translation("You get {round} at {value}", "Você ganha {round}", "")
        self.assertTrue(needs_model)
        self.assertIsNone(text)

    def test_restores_color_around_the_source_param(self):
        source = "Go <color=bc0b36>{multiplier}</color> now please stay"
        text, needs_model = draft_translation(source, "Vai {multiplier} agora", "")
        self.assertFalse(needs_model)
        self.assertEqual(text, "Vai <color=bc0b36>{multiplier}</color> agora")

    def test_resolve_skips_model_when_the_draft_is_final(self):
        ready, pending = resolve_jobs(
            [
                {
                    "path": ["A"],
                    "source": "Hello,\nworld",
                    "translation": "Olá mundo",
                    "note": "",
                    "maxParagraph": 6,
                }
            ]
        )
        self.assertEqual(ready[("A",)], "Olá\nmundo")
        self.assertEqual(pending, [])


class ValidateTest(unittest.TestCase):
    def test_params_color_and_length(self):
        source = "You get {round} at {value}"
        self.assertEqual(validate_translation(source, "Bạn được {round} ở {value}", 80), [])
        self.assertTrue(validate_translation(source, "Bạn được {rodadas} ở {valor}", 80))
        long_line = validate_translation(source, "Bạn được {round} ở {value} và câu này dài", 10)
        self.assertTrue(any("maxParagraph" in error for error in long_line))
        self.assertEqual(validate_translation("Hi", "MÁXIMO", 3), [])
        self.assertTrue(validate_translation("Hi", "你好世界", 2))
        colored = "at <color=bc0b36>{multiplier}</color> now"
        self.assertEqual(
            validate_translation(colored, "em <color=bc0b36>{multiplier}</color> agora", 80),
            [],
        )
        self.assertTrue(any("thẻ màu" in error for error in validate_translation(colored, "em {multiplier} agora", 80)))

    def test_model_json_and_apply(self):
        raw = 'Kết quả:\n```json\n{"items":[{"path":["txt","one"],"text":"Olá {name}"}]}\n```'
        jobs = [{"path": ["txt", "one"], "source": "Hello {name}", "maxParagraph": 20}]
        mapping = checked_mapping(jobs, parse_model_json(raw))
        self.assertEqual(mapping[("txt", "one")], "Olá {name}")
        tree = {"txt": {"one": "Hello {name}"}, "keep": "MAX"}
        updated = apply_translations(tree, mapping)
        self.assertEqual(updated["txt"]["one"], "Olá {name}")
        self.assertEqual(tree["txt"]["one"], "Hello {name}")
        self.assertEqual(updated["keep"], "MAX")
        encoded = json.dumps(updated, ensure_ascii=False)
        self.assertIn("Olá", encoded)

    def test_report_shows_paragraphs(self):
        result = MatchResult([], [], [], ["TEXT_MAX"], [])
        report = render_report(
            "LangEn2989.json",
            "Lang-PT.json",
            "text localize",
            URL,
            [("NO_MONEY", "Saldo\ninsuficiente")],
            result,
        )
        self.assertIn("NO_MONEY", report)
        self.assertIn("Saldo\\ninsuficiente", report)
        self.assertIn("TEXT_MAX", report)


if __name__ == "__main__":
    unittest.main()
