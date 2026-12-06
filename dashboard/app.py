"""RentSearch dashboard entry point:  streamlit run dashboard/app.py

The map is the primary view: apartments as dots, click one to see everything around it.

A shim. All the UI lives in the `rentsearch_dashboard` package so that `lint-imports`
scans it -- a Streamlit page is a loose script, and the layer contract would not see a
forbidden import made from one.
"""

from rentsearch_dashboard.map_view import render

render()
