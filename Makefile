# Standard-library Python; no install step. Leaks fail the build.
PYTHON ?= python3
.PHONY: demo test

demo:    ## charge, try to edit it, reverse it
	$(PYTHON) demo.py

test:   ## run the suite (raw-SQL tests prove the rules live in the database)
	$(PYTHON) -W error::ResourceWarning -m unittest discover -s tests -v
