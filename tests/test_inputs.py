"""Number files as people actually save them."""

import pytest

from ratecenter.inputs import InputError, read_numbers

A, B = "+12252240001", "+15042943100"


def write(tmp_path, content, name="numbers.txt"):
    path = tmp_path / name
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return path


class TestRead:
    @pytest.mark.parametrize("content", [
        "225-224-0001\n(504) 294-3100\n",
        "\ufeff225-224-0001\r\n504.294.3100\r\n",
        "# from the call log\n+1 225 224 0001\n\n5042943100",
        "number\n2252240001\n5042943100\n",
        "Name,Phone Number\nA,225-224-0001\nB,504-294-3100\n",
        "Name;Telephone\nA;225-224-0001\nB;504-294-3100\n",
        "Name\tMobile\nA\t225-224-0001\nB\t504-294-3100\n",
        "2252240001,\n5042943100,\n",
        "number\n2252240001\n5042943100\n".encode("utf-16"),
        "name,phone\nJosé,2252240001\nB,5042943100\n".encode("cp1252"),
    ])
    def test_the_same_two_numbers(self, tmp_path, content):
        found = read_numbers(write(tmp_path, content))
        assert found.e164 == [A, B]
        assert found.unusable == []

    def test_what_was_left_out_is_named_and_counted(self, tmp_path):
        found = read_numbers(write(
            tmp_path, "225-224-0001 x9\n+52 55 1234 5678\n(225) 224-0001\n504-294-3100\nn/a\n"
        ))
        assert found.e164 == [A, B]
        assert found.unusable == [(2, "+52 55 1234 5678"), (5, "n/a")]
        assert (found.repeats, found.extensions) == (1, 1)

    @pytest.mark.parametrize("content, said", [
        (b"PK\x03\x04rest", "Save it as CSV"),
        (b"\xd0\xcf\x11\xe0rest", "Save it as CSV"),
        (b"abc\x00def", "not a text file"),
        (b"\n  \n", "is empty"),
        (b"who,where\nA,B\n", "head the one with the phone numbers 'number'"),
        (b"hello\n", "No US or Canadian phone numbers"),
    ])
    def test_a_file_that_cannot_be_used_says_why(self, tmp_path, content, said):
        with pytest.raises(InputError, match=said):
            read_numbers(write(tmp_path, content))

    def test_a_missing_file(self, tmp_path):
        with pytest.raises(InputError, match="not found"):
            read_numbers(tmp_path / "nope.txt")
