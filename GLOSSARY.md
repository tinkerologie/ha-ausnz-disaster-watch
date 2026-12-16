# Australia and New Zealand Disaster Watch

A Home Assistant integration that aggregates emergency warnings, incidents, weather warnings, fire danger, river gauges, dam storages, and related feeds across Australia and New Zealand.

## Language

**Located Hazard**:
An emergency warning or incident that carries real geographic coordinates or a boundary polygon from its issuing agency, driving warning levels, map pins, emergency alerts, and active threat polling.
_Avoid_: Unlocated warning, synthetic pin

**Weather Warning**:
A meteorological warning without geographic polygon geometry (such as a BoM or MetService warning), surfaced in the weather warnings list and summaries without placing a map pin or elevating the located emergency state.
_Avoid_: Hazard, incident
