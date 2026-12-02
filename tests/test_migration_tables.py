import unittest

from migration_tables import convert_html_tables


class TableConversionTests(unittest.TestCase):
    def test_pdf_wrapper_preserves_surrounding_text_and_image(self):
        image = "![](/api/system/img/0123456789abcdef01234567.jpeg)"
        original = (f"说明  \n\n<html><body><table><tr><td>甲</td><td>A &amp; B|C</td>"
                    f"</tr></table></body></html>\n{image}\n")
        converted, count, skipped = convert_html_tables(original)
        self.assertEqual(converted, f"说明  \n\n|  |  |\n| --- | --- |\n| 甲 | A & B\\|C |\n\n{image}\n")
        self.assertEqual((count, skipped), (1, []))
        self.assertEqual(convert_html_tables(converted), (converted, 0, []))

    def test_explicit_header_and_html_image(self):
        original = ('<TABLE><thead><tr><th>插图</th></tr></thead><tbody>'
                    '<tr><td><img src="/api/system/img/image.jpeg" alt="示意图" /></td></tr></tbody></TABLE>')
        self.assertEqual(convert_html_tables(original),
                         ('| 插图 |\n| --- |\n| ![示意图](</api/system/img/image.jpeg>) |', 1, []))

    def test_complex_and_unsafe_tables_remain_original(self):
        for cell, reason in (
            ('<td colspan="2">甲</td>', 'merged_cells'),
            ('<td>\n<table><tr><td>甲</td></tr></table>\n</td>', 'unsupported_structure'),
            ('<td><img src="javascript:alert(1)"></td>', 'unsupported_link'),
        ):
            with self.subTest(reason=reason):
                text = f'<table><tr>{cell}</tr></table>'
                self.assertEqual(convert_html_tables(text), (text, 0, [reason]))

    def test_fenced_and_inline_code_and_comments_remain_original(self):
        table = '<table><tr><td>甲</td></tr></table>'
        examples = f'```html\n{table}\n```\n\n`{table}`\n\n<!--\n{table}\n-->'
        self.assertEqual(convert_html_tables(examples), (examples, 0, []))
        text, count, skipped = convert_html_tables(f'{examples}\n\n{table}')
        self.assertEqual(text, f'{examples}\n\n|  |\n| --- |\n| 甲 |')
        self.assertEqual((count, skipped), (1, []))
