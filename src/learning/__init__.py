"""Learning lab: pure-Python track-record, calibration and Markov-chain helpers.

Nothing in this package touches the database or any network service. Inputs are plain
rows (dicts) shaped like `call_scores` joined to `trade_calls`, or plain state sequences,
so the same code runs in tests, in an offline script over a CSV export, and later behind
a route.
"""
