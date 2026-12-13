"""Gate a staged commit on the review bot's approval of that exact head.

`may_publish` decides whether the lane may push the staged commit to the
outside project: only when the review bot approved that exact head.
`same_tree` decides whether the upstream pull request tree equals the
approved staged tree, before the upstream PR is linked to its lease.
"""


def may_publish(staged_head, review_head, review_state):
    if review_state != "APPROVED":
        return "not-approved"
    if review_head != staged_head:
        return "stale-approval"
    return "ok"


def same_tree(staged_tree, upstream_tree):
    if upstream_tree is None:
        return "not-pushed"
    if upstream_tree != staged_tree:
        return "tree-mismatch"
    return "ok"
