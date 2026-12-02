.PHONY: test lint host-test fpga-test board-test

test: board-test fpga-test host-test

board-test:
	$(MAKE) -C board test

fpga-test:
	$(MAKE) -C fpga test lint

host-test:
	PYTHONPATH=host python3 -m unittest discover -s tests -v

lint:
	$(MAKE) -C fpga lint
	python3 -m compileall -q control.py host/coherent_rx
