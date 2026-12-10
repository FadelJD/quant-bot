# Handoff note template

Copy to `docs/handoff/<plan_id>.md` (for example `docs/handoff/02c.md`). One note per lane. The
wave gate appends the summary line to `docs/BUILD_LOG.md` and moves "Owner decisions" into
`docs/OWNER_TODO.md`; lanes never edit those files themselves (master index, section 4).

```markdown
# <plan_id> handoff · <date>
Summary line (goes to BUILD_LOG):
Done:
Not done and why:
Defects closed (ids from the register):
Contract changes (additive made / breaking requested):
Dependency requests:
Owner decisions (dated, with the default taken):
Smoke gate: pass | fail (output tail)
```

A defect is **closed** only when a named test or check would fail if it came back; name it.
Otherwise it is **deferred**, with the reason. Requests for files the lane does not own go in the
PR description (exact file, exact diff, why) and are repeated here.
