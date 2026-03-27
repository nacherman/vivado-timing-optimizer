#============================================================================
# vivado-timing-optimizer Makefile
# Author: Nils_Achermann
#============================================================================

PYTHON  ?= python3
VENV    ?= .venv
PIP     := $(VENV)/bin/pip
VTOPT   := ./vtopt

.PHONY: help install check clean test status

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}'

install:  ## Create venv and install all Python dependencies (~293 MB)
	$(PYTHON) -m venv $(VENV)
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements.txt
	@echo ""
	@echo "Installation complete. Activate with:"
	@echo "  source $(VENV)/bin/activate"
	@echo ""
	@echo "Or run directly:"
	@echo "  $(VENV)/bin/python vtopt status"

install-full: install  ## Install including RapidWright (optional, +200 MB, needs JDK 11+)
	$(PIP) install rapidwright

check: ## Verify all dependencies are available
	@$(PYTHON) -c "import networkx; print('  networkx', networkx.__version__)" 2>/dev/null || echo "  networkx MISSING"
	@$(PYTHON) -c "import sklearn; print('  scikit-learn', sklearn.__version__)" 2>/dev/null || echo "  scikit-learn MISSING"
	@$(PYTHON) -c "import numpy; print('  numpy', numpy.__version__)" 2>/dev/null || echo "  numpy MISSING"
	@$(PYTHON) -c "import pandas; print('  pandas', pandas.__version__)" 2>/dev/null || echo "  pandas MISSING"
	@$(PYTHON) -c "import scipy; print('  scipy', scipy.__version__)" 2>/dev/null || echo "  scipy MISSING"
	@$(PYTHON) -c "import matplotlib; print('  matplotlib', matplotlib.__version__)" 2>/dev/null || echo "  matplotlib MISSING (optional)"
	@which vivado >/dev/null 2>&1 && echo "  vivado $$(vivado -version 2>/dev/null | head -1)" || echo "  vivado NOT FOUND"

status:  ## Show tool status
	$(PYTHON) $(VTOPT) status

test:  ## Run basic syntax checks on all Python files
	@for f in src/*.py vtopt; do \
		$(PYTHON) -m py_compile $$f && echo "  OK $$f" || echo "  FAIL $$f"; \
	done

clean:  ## Remove venv, __pycache__, and temporary files
	rm -rf $(VENV) __pycache__ src/__pycache__
	rm -f src/*.pyc
