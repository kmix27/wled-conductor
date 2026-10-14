"""Short snippets for the Concepts pages, run after the tutorial's setup."""

from wled_conductor import Installation


async def namespace(inst: Installation):
    # --8<-- [start:seg_idx]
    print(inst.seg_idx["p1_s2_beam"])  # {'cidx': 1, 'sidx': 5} -- p1, segment id 5
    # --8<-- [end:seg_idx]


async def tags(inst: Installation):
    # --8<-- [start:tags_for]
    print(sorted(inst.tags_for("p0_s1_post")))
    # ['odd', 'p0', 'post', 'primary', 's1', 'street']
    # --8<-- [end:tags_for]
