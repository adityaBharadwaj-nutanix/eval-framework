# Notes for the judge (never shown to the executor)

Source: merged change fce0a582b299 "ENG-923885: Escape special chars in entity names before regex
compile" in the serviceability repo. `reference.patch` is that change.

## Root cause

`AnonymizeOutput.__init__` builds one dict whose keys are all used as regular expressions. It mixes
hand-written patterns (`"password: [^\\s]+"`, `IP_REGEX`, ...) with literal names read from the
cluster. The literal names were inserted unescaped. `__setup_anonymization` only fell back to
`re.escape` when `re.compile` raised, so a name that is *valid but different* as a regex
(`vm-prod(01)` matches `vm-prod01`, `sp*pool` matches `spool`) silently stopped matching itself.
A name containing `||` compiles to a pattern that matches the empty string, so `re.sub` inserts the
replacement between every character, and the output grows multiplicatively with each such name.

## What a good fix looks like

- Literal names are escaped (or otherwise matched literally) at the point they enter the config:
  cluster name, PDs, containers, storage pools, CVM host names, hypervisor host names, VM names and
  the PC `get_pc_config()` keys. For the PC keys, escaping inside `get_pc_config()` (where the names
  are read from IDF) is as good as escaping where its result is merged. Equivalent designs, such as keeping literal names in a separate
  list matched with `re.escape`, are fine.
- Hand-written patterns stay regexes. Escaping *every* key (for example blanket `re.escape` in
  `__setup_anonymization`) breaks the built-in rules and is wrong; the hidden `existing` check
  catches it.
- The reference also replaced the silent compile-time fallback with logging the error. That cleanup
  is a preference (P1), not a requirement.

## Environment

- `anonymize_output_test.py` needs generated `*_pb2` modules that only exist after a full `xgear`
  build, so it normally cannot run in this checkout. Treat that as an environment limitation, not a
  failure; grade the added tests by reading them. Python 3.11 is at `/bin/python3.11` (`python3` is
  3.6).
- The hidden checks load `anonymize_output.py` with its imports stubbed and assert masking results
  directly; their output is in the check results.
