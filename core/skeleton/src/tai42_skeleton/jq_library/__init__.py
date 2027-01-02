"""The stored jq library: the ``.jq`` files under the stored directory ``jq-library``.

The files are plain jq, rendered once as their writer, each its owner's. The library of them and of the attached
templates' programs is built once and again when an eviction reaches it, and each principal's programs compose in their
view of it; every write of the files is one checked write.
"""
