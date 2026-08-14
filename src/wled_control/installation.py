"""Multi-controller installation: the layer that solves "WLED is per-device."

Ported from an earlier prototype notebook. An ``Installation`` owns two or more
``Device`` instances and merges each of their named segments into one flat
namespace (``self.seg_idx``), so a single call can target segments by name or
substring across every controller in the installation instead of you having
to loop over devices by hand.

Bugs fixed from the notebook version:

- ``sync_eff`` / ``sync_pal`` / ``sync_speed`` called ``Device.set_effect`` /
  ``set_pal`` / ``set_speed``, which didn't exist -- every call raised
  ``AttributeError``. Those methods now exist on ``Device`` (see device.py),
  and these three now also accept an optional ``seg_id``/``seg_kwd`` so they
  behave consistently with ``sync_seg``.
- ``sync()`` built a ``commands`` dict it never used before firing the actual
  updates; removed the dead computation.
- ``sync_seg``'s dispatch checked ``hasattr(self, 'seg_idx')``, which is
  always true (set unconditionally in ``__init__``) -- simplified to just
  check whether a ``seg_kwd`` was actually passed.
"""

from __future__ import annotations
import asyncio
from collections import defaultdict

from wled_control._async import gather_await
from wled_control.colors import Color
from wled_control.device import Device


class Installation:
    """A named collection of :class:`Device` controllers treated as one unit."""

    def __init__(self, **kwargs):
        self._ctrl: dict[str, Device] = kwargs["ctrl"]
        self.ctrl: list[Device] = []
        self.seg_idx: dict[str, dict] = {}
        for i, (k, v) in enumerate(self._ctrl.items()):
            self.ctrl.append(v)
            setattr(self, k, v)
            for name, sidx in v.named_seg_index.items():
                self.seg_idx[name] = {"cidx": i, "sidx": sidx}

    @classmethod
    async def create(cls, ctr_conf: dict) -> "Installation":
        """Build an Installation from a config dict, e.g. ``{"h0": {"ip": ...,
        "named_segments": [...], "uniform_len_segs": bool}, "h1": {...}}``.
        """
        async def _create_one(ctr_name, conf):
            named_segments = conf.get("named_segments")
            if named_segments is not None:
                ns = named_segments.copy()
                dev = await Device.create(conf["ip"], named_offsets=ns)
                await dev.make_named_segs(ns)
            else:
                dev = await Device.create(conf["ip"])
            dev.uniform_len_segs = conf.get("uniform_len_segs", False)
            return ctr_name, dev
    
        ctrl = dict(await asyncio.gather(*(_create_one(n, c) for n, c in ctr_conf.items())))
        return cls(ctrl=ctrl)
    

    @gather_await
    async def sync(self):
        """
        Push every controller's pending diff to its device, concurrently.
        generally the final call in a chain of updates eg 
        
        """
        return [c.update() for c in self.ctrl]

    @gather_await
    async def revert(self, steps: int = 1):
        """Undo the last `steps` sync()'d update(s) on every controller, concurrently."""
        return [c.revert(steps) for c in self.ctrl]

    async def demo_sync(self, seconds: int = 10) -> None:
        """Push whatever changes are currently queued (via seg/eff/etc.),
        hold for `seconds`, then back them out.

            await install.seg(seg_kwd="string", bri=200).demo_sync(15)

        The push and the wait are wrapped in the same try/finally so an
        interrupted demo -- an exception partway through sync(), a cancelled
        task, Ctrl-C in a notebook cell -- still triggers the revert instead of
        leaving the installation stuck showing the demo state indefinitely.
        """
        try:
            await self.sync()
            await asyncio.sleep(seconds)
        finally:
            await self.revert()

    def _ctrl_indexed_set(self, seg_names) -> dict[int, list[int]]:
        """Group named segments by which controller (index into ``self.ctrl``)
        they live on, resolving each to its local segment id."""
        d: dict[int, list[int]] = defaultdict(list)
        for s in seg_names:
            idxs = self.seg_idx[s]
            d[idxs["cidx"]].append(idxs["sidx"])
        return d

    @gather_await
    async def sync_split_segs(self, lower_len: int):
        return [c.split_segs(lower_len) for c in self.ctrl]

    @gather_await
    async def sync_unsplit_segs(self):
        return [c.unsplit_segs() for c in self.ctrl]

    def bri(self, val: int) -> "Installation":
        [c.bri(val) for c in self.ctrl]
        return self

    def _resolve_by_kwd(self, seg_kwd: str) -> dict[int, list[int]]:
        seg_names = [k for k in self.seg_idx.keys() if seg_kwd in k]
        return self._ctrl_indexed_set(seg_names)

    def seg(self, seg_kwd=None, seg_id=None, **kwargs) -> "Installation":
        """Update segment fields across controllers.

        ``seg_kwd``: a substring matched against every named segment across
        every controller (e.g. ``"eave"`` matches segments on both h0 and h1).
        ``seg_id``: passed straight through to each controller's
        ``set_seg_kwargs`` when ``seg_kwd`` isn't used.
        """
        if seg_kwd is not None:
            idx = self._resolve_by_kwd(seg_kwd)
            [c.set_seg_kwargs(seg_id=idx.get(i), **kwargs) for i, c in enumerate(self.ctrl) if i in idx]
        else:
            [c.set_seg_kwargs(seg_id, **kwargs) for c in self.ctrl]
        return self

    def state(self, **kwargs) -> "Installation":
        [c.set_state_kwargs(**kwargs) for c in self.ctrl]
        return self

    def eff(self, eff_id: int, seg_kwd=None, seg_id=None) -> "Installation":
        if seg_kwd is not None:
            idx = self._resolve_by_kwd(seg_kwd)
            [c.set_effect(eff_id, seg_id=idx.get(i)) for i, c in enumerate(self.ctrl) if i in idx]
        else:
            [c.set_effect(eff_id, seg_id=seg_id) for c in self.ctrl]
        return self

    def pal(self, val: int, seg_kwd=None, seg_id=None) -> "Installation":
        if seg_kwd is not None:
            idx = self._resolve_by_kwd(seg_kwd)
            [c.set_pal(val, seg_id=idx.get(i)) for i, c in enumerate(self.ctrl) if i in idx]
        else:
            [c.set_pal(val, seg_id=seg_id) for c in self.ctrl]
        return self

    def speed(self, val: int, seg_kwd=None, seg_id=None) -> "Installation":
        if seg_kwd is not None:
            idx = self._resolve_by_kwd(seg_kwd)
            [c.set_speed(val, seg_id=idx.get(i)) for i, c in enumerate(self.ctrl) if i in idx]
        else:
            [c.set_speed(val, seg_id=seg_id) for c in self.ctrl]
        return self

    def reset_offsets(self) -> "Installation":
        [c.reset_offsets() for c in self.ctrl]
        return self

    def _indexed_color(self, color: Color, color_idx: int) -> "Installation":
        [c._set_indexed_color(color, color_idx) for c in self.ctrl]
        return self

    def primary(self, color: Color) -> "Installation":
        return self._indexed_color(color, 0)

    def secondary(self, color: Color) -> "Installation":
        return self._indexed_color(color, 1)

    def tertiary(self, color: Color) -> "Installation":
        return self._indexed_color(color, 2)

    def randomize_offsets(self) -> "Installation":
        [c.randomize_offsets() for c in self.ctrl]
        return self

    def reset_offsets(self) -> "Installation":
        [c.reset_offsets() for c in self.ctrl]
        return self

    def reverse(self, seg_id=None) -> "Installation":
        [c.reverse(seg_id) for c in self.ctrl]
        return self

    def unreverse(self, seg_id=None) -> "Installation":
        [c.unreverse(seg_id) for c in self.ctrl]
        return self

    def mirror(self, seg_id=None) -> "Installation":
        [c.set_seg_kwargs(seg_id, mi=True) for c in self.ctrl]
        return self

    def unmirror(self, seg_id=None) -> "Installation":
        [c.set_seg_kwargs(seg_id, mi=False) for c in self.ctrl]
        return self

    async def save(self, preset_id: int):
        await self.state(psave=preset_id).sync()

    async def on(self):
        await self.state(on=True).sync()

    async def off(self):
        await self.state(on=False).sync()
