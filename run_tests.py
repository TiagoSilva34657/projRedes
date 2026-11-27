"""Corre todos os testes: python run_tests.py"""
import sys
try:
    import pytest
except ImportError:
    sys.exit("Falta o pytest. Instala com:  pip install pytest")
sys.exit(pytest.main(["-v", "tests"]))
