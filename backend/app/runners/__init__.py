"""Silent headless subsurface runner support (Surfer / SNAP / QGIS).

The backend never launches desktop executables itself: it stages jobs in the
shared runner workspaces and forwards execution to the Windows ``desktop_bridge``
which owns the real silent (``Visible = False`` / ``CREATE_NO_WINDOW``) runs.
"""