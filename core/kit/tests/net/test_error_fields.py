"""``error_fields_text``: the named fields of an error body, in the order given, cut to 500 characters."""

from __future__ import annotations

from tai42_kit.net import error_fields_text


def test_each_field_is_written_by_its_kind_in_the_order_of_the_names():
    body = {"list": [2, "a"], "text": "it's", "object": {"b": 1, "a": None}, "code": 7, "none": None}
    assert error_fields_text(body, ("code", "text", "list", "object", "none")) == (
        """code=7 text="it's" list=[2,"a"] object={"a":null,"b":1} none=None"""
    )


def test_an_absent_field_and_one_not_named_are_left_out():
    assert error_fields_text({"code": 1, "other": 2}, ("message", "code")) == "code=1"
    assert error_fields_text({"other": 2}, ("message", "code")) == ""


def test_the_whole_is_cut_at_500_characters():
    text = error_fields_text({"code": 1, "message": "x" * 600}, ("code", "message"))
    assert text == "code=1 message='" + "x" * 484
    assert len(text) == 500
