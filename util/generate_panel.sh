#!/bin/bash

SCRIPTDIR="$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"

. "${SCRIPTDIR}/venv/bin/activate"

"${SCRIPTDIR}/panelize.py" \
	"${SCRIPTDIR}/../power/power.kicad_pcb" \
	"${SCRIPTDIR}/../sensors/sensors.kicad_pcb" \
	"${SCRIPTDIR}/../panel/panel.kicad_pcb"

deactivate
