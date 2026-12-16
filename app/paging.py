"""Totals for paginated lists."""


def known_total(offset: int, rows: int, asked: int) -> int | None:
    """The full row count when this page already proves it, else None (then COUNT is needed).

    `rows` came back for a query with LIMIT `asked`. Fewer than asked means the list ended here;
    an empty page past the start only says the list is no longer than `offset`.
    """
    return offset + rows if rows < asked and (rows or not offset) else None
