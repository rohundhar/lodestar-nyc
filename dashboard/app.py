"""RentSearch dashboard entry point:  streamlit run dashboard/app.py

A shim. All the UI lives in the `rentsearch_dashboard` package so that
`lint-imports` scans it -- a Streamlit page is a loose script, and the layer contract
would not see a forbidden import made from one.
"""

from rentsearch_dashboard.home import render

render()
