"""Structured "find" searches: flexible questions in, strict cited tables out.

parse.py      loose question -> FindQuery (type + constraints)
expand.py     FindQuery -> search variants
records.py    search results / schema.org JSON-LD -> records
check.py      does a record match the question? (+ evidence)
merge.py      one record per real-world entity
trust.py      credibility: source trust + corroboration
run.py        the orchestration (run_find)
"""
