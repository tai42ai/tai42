"""A block whose renders no enclosing template reads block records."""

from tai42_skeleton.template.reads import record_template_read, template_reads, unrecorded_reads


def test_reads_inside_the_block_reach_only_the_blocks_opened_inside_it() -> None:
    with template_reads() as outer:
        record_template_read("before")
        with unrecorded_reads():
            record_template_read("hidden")
            with template_reads() as inner:
                record_template_read("inside")
        record_template_read("after")
    assert outer == {"before", "after"}
    assert inner == {"inside"}
