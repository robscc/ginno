import difflib

from documents import page, snapshot
from dws import Error


def difference(before, after):
    changes = []
    clipped = False
    if before != after:
        if before.count("\n") + after.count("\n") > 20000:
            return dict(
                changes=[
                    dict(type="delete", before=before[:400], after=""),
                    dict(type="add", before="", after=after[:400]),
                ],
                changed=True,
                truncated=True,
                exact=False,
                message="行数过多，仅展示两版开头",
            )
        left, right = before.split("\n"), after.split("\n")
        if len(left) * len(right) > 2_000_000 or len(left) + len(right) > 20000:
            ops = [("delete", 0, len(left), 0, 0), ("insert", 0, 0, 0, len(right))]
            clipped = True
        else:
            ops = difflib.SequenceMatcher(None, left, right).get_opcodes()
        for kind, a, b, c, d in ops:
            if kind == "equal":
                continue
            if len(changes) >= 12:
                clipped = True
                break
            old, new = "\n".join(left[a:b]), "\n".join(right[c:d])
            clipped |= max(len(old), len(new)) > 400
            changes.append(
                dict(
                    type="add" if kind == "insert" else kind,
                    before=old[:400],
                    after=new[:400],
                )
            )
    return dict(
        changes=changes,
        changed=before != after,
        truncated=clipped,
        exact=not clipped,
        message="差异较大，仅展示部分片段" if clipped else "按 Markdown 行对比",
    )


async def compare(cli, profile, node, start, end):
    if not 0 <= min(start, end) <= max(start, end) < 10**18:
        raise Error("版本号超出范围")
    missing = {str(start), str(end)}
    cursor = None
    for _ in range(5):
        data = await cli.call("versions", profile, node=node, limit=20, cursor=cursor)
        for item in page(data):
            missing.discard(str(item.get("version", item.get("historyVersion"))))
        cursor = data.get("nextCursor")
        if not missing or not cursor:
            break
    if missing:
        raise Error("无法验证所选版本")
    before = await snapshot(cli, profile, node, start)
    after = await snapshot(cli, profile, node, end)
    return dict(
        view="changes",
        fromVersion=start,
        toVersion=end,
        **difference(before["markdown"], after["markdown"]),
    )
