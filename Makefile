PYTHON ?= python

.PHONY: demo test run
demo:
	$(PYTHON) -m seatledger.demo

test:
	$(PYTHON) -m unittest discover -v

run:
	$(PYTHON) -m seatledger.server
