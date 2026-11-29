import inspect
import io
import tokenize
import unittest

from homelab.docs_page import _parameter_table


class NestedRowClassTests(unittest.TestCase):
    def test_nested_class_quote_stays_outside_the_fstring_expression(self):
        source = inspect.getsource(_parameter_table)
        delimiter = None
        depth = 0
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            kind = tokenize.tok_name[tok.exact_type]
            if kind == "FSTRING_START":
                delimiter = tok.string[-1]
                depth = 0
            elif kind == "FSTRING_END":
                delimiter = None
                depth = 0
            elif kind == "LBRACE" and delimiter is not None:
                depth += 1
            elif kind == "RBRACE" and delimiter is not None and depth:
                depth -= 1
            elif (
                kind == "STRING" and delimiter is not None and depth and tok.string[:1] == delimiter
            ):
                self.fail(
                    f"line {tok.start[0]} reuses the f-string {delimiter} quote inside the expression"
                )
        self.assertIn(' class="nested"', source)
