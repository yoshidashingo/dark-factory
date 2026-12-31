from . import check_python

check_python()

from .cli import main

raise SystemExit(main())
