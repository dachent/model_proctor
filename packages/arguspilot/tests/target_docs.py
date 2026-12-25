"""target_docs — the two target documents the dispatch tests share.

Invented data only: the lane names, the repo and the ticket are fixtures of this
repository's tests, and no real project, ticket or credential appears here.
"""
TARGET = {"key": "t-1", "lane": "s7a/lane-a", "repo": "example/assignment",
          "tracker_ticket": "PROJ-1", "base_ref": "integration/s1",
          "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
          "selection": {"keys": ["PROJ-1"]}}


def other(key, lane):
    """A second target, the same shape, another lane."""
    body = {"key": key, "lane": lane, "repo": TARGET["repo"],
            "tracker_ticket": TARGET["tracker_ticket"],
            "base_ref": TARGET["base_ref"],
            "data_policy": dict(TARGET["data_policy"]),
            "selection": {"keys": [TARGET["tracker_ticket"]]}}
    return body
