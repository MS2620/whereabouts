"""Valhalla contract regression tests for backend.matching.

The JSON fixtures below are genuine ``/trace_attributes`` responses captured from
Valhalla 3.9.3 (the version pinned by ``tools/README.md``) running against a
tiny three-way synthetic OSM road network (one primary way whose junction
splits it into two directed edges, and one residential way with no maxspeed).
They are replayed through ``http_transport`` so no Valhalla or network is needed
at test time, while the assertions pin real engine semantics:

* ``edge.length`` is already trimmed to the traversed span of a partial edge
  (``source_percent_along`` / ``target_percent_along`` are present), so applying
  the plan's ``distance_along_edge`` trim again double-trims it.
* ``matched_points[].distance_along_edge`` is a fraction of the *full* edge.
* ``edge.way_id`` repeats across directed edges and across out-and-back
  traversals, so chunk stitching needs the stable directed ``edge.id``.
* ``matched.type == "interpolated"`` is a valid snap, not a dropped point.
"""
from __future__ import annotations

import json

import httpx
import pytest

from backend import matching
from backend.geo import haversine_m

LAT0 = 57.6480
LON0 = -3.3500
T0 = 1797287000

_FIXTURES = json.loads(r"""{"same_edge":{"units":"kilometers","shape":"_wp}lBn_lkE?ovA?o{A","edges":[{"speed_limit":48,"way_id":5001,"id":100689568,"end_shape_index":2,"begin_shape_index":0,"road_class":"primary","speed":48,"length":0.171,"source_percent_along":0.208,"target_percent_along":0.808,"names":["Test Road","A96"]}],"matched_points":[{"lon":-3.349,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.208333},{"lon":-3.34876,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.258333},{"lon":-3.34852,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.308333},{"lon":-3.34828,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.358333},{"lon":-3.34804,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.408333},{"lon":-3.3478,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.458333},{"lon":-3.34756,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.508333},{"lon":-3.34732,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.558333},{"lon":-3.34708,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.608333},{"lon":-3.34684,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.658333},{"lon":-3.3466,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.708333},{"lon":-3.34636,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.758333},{"lon":-3.34612,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.808333}]},"cross_full":{"units":"kilometers","shape":"_wp}lB~}mkE?_uC?_uC?_uC?_hB","edges":[{"speed_limit":48,"way_id":5001,"id":100689568,"end_shape_index":2,"begin_shape_index":0,"road_class":"primary","speed":48,"length":0.286,"names":["Test Road","A96"]},{"speed_limit":48,"way_id":5001,"id":33580704,"end_shape_index":4,"begin_shape_index":2,"road_class":"primary","speed":48,"length":0.243,"target_percent_along":0.566,"names":["Test Road","A96"]}],"matched_points":[{"lon":-3.349999,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.0},{"lon":-3.34976,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.05},{"lon":-3.34952,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.1},{"lon":-3.34928,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.15},{"lon":-3.34904,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.2},{"lon":-3.3488,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.25},{"lon":-3.34856,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.3},{"lon":-3.34832,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.35},{"lon":-3.34808,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.4},{"lon":-3.34784,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.45},{"lon":-3.3476,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.499999},{"lon":-3.34736,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.55},{"lon":-3.34712,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.6},{"lon":-3.34688,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.65},{"lon":-3.34664,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.7},{"lon":-3.3464,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.75},{"lon":-3.34616,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.8},{"lon":-3.34592,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.85},{"lon":-3.34568,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.9},{"lon":-3.34544,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.95},{"lon":-3.345199,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":1.0},{"lon":-3.34496,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.033333},{"lon":-3.34472,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.066666},{"lon":-3.34448,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.1},{"lon":-3.34424,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.133333},{"lon":-3.344,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.166666},{"lon":-3.34376,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.2},{"lon":-3.34352,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.233333},{"lon":-3.34328,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.266666},{"lon":-3.34304,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.3},{"lon":-3.3428,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.333333},{"lon":-3.34256,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.366666},{"lon":-3.34232,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.4},{"lon":-3.34208,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.433333},{"lon":-3.34184,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.466666},{"lon":-3.3416,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.5},{"lon":-3.34136,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.533333},{"lon":-3.34112,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.566666}]},"chunk1":{"units":"kilometers","shape":"_wp}lB~}mkE?_uC?_uC?_l@","edges":[{"speed_limit":48,"way_id":5001,"id":100689568,"end_shape_index":2,"begin_shape_index":0,"road_class":"primary","speed":48,"length":0.286,"names":["Test Road","A96"]},{"speed_limit":48,"way_id":5001,"id":33580704,"end_shape_index":3,"begin_shape_index":2,"road_class":"primary","speed":48,"length":0.042,"target_percent_along":0.1,"names":["Test Road","A96"]}],"matched_points":[{"lon":-3.349999,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.0},{"lon":-3.34976,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.05},{"lon":-3.34952,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.1},{"lon":-3.34928,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.15},{"lon":-3.34904,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.2},{"lon":-3.3488,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.25},{"lon":-3.34856,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.3},{"lon":-3.34832,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.35},{"lon":-3.34808,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.4},{"lon":-3.34784,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.45},{"lon":-3.3476,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.499999},{"lon":-3.34736,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.55},{"lon":-3.34712,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.6},{"lon":-3.34688,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.65},{"lon":-3.34664,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.7},{"lon":-3.3464,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.75},{"lon":-3.34616,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.8},{"lon":-3.34592,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.85},{"lon":-3.34568,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.9},{"lon":-3.34544,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.95},{"lon":-3.345199,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":1.0},{"lon":-3.34496,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.033333},{"lon":-3.34472,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.066666},{"lon":-3.34448,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.1}]},"chunk2":{"units":"kilometers","shape":"_wp}lB~`ekE?_N?_uC?_hB","edges":[{"speed_limit":48,"way_id":5001,"id":100689568,"end_shape_index":1,"begin_shape_index":0,"road_class":"primary","speed":48,"length":0.014,"source_percent_along":0.949,"names":["Test Road","A96"]},{"speed_limit":48,"way_id":5001,"id":33580704,"end_shape_index":3,"begin_shape_index":1,"road_class":"primary","speed":48,"length":0.243,"target_percent_along":0.566,"names":["Test Road","A96"]}],"matched_points":[{"lon":-3.34544,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.95},{"lon":-3.345199,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":1.0},{"lon":-3.34496,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.033333},{"lon":-3.34472,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.066666},{"lon":-3.34448,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.1},{"lon":-3.34424,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.133333},{"lon":-3.344,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.166666},{"lon":-3.34376,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.2},{"lon":-3.34352,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.233333},{"lon":-3.34328,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.266666},{"lon":-3.34304,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.3},{"lon":-3.3428,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.333333},{"lon":-3.34256,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.366666},{"lon":-3.34232,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.4},{"lon":-3.34208,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.433333},{"lon":-3.34184,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.466666},{"lon":-3.3416,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.5},{"lon":-3.34136,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.533333},{"lon":-3.34112,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.566666}]},"residential":{"units":"kilometers","shape":"_}h}lB~qdkE_|B?ooB?","edges":[{"way_id":5002,"id":107465746,"end_shape_index":2,"begin_shape_index":0,"road_class":"residential","speed":35,"length":0.422,"target_percent_along":0.949,"names":["Junction Street"]}],"matched_points":[{"lon":-3.345199,"lat":57.644,"type":"matched","edge_index":0,"distance_along_edge":0.0},{"lon":-3.345199,"lat":57.6442,"type":"matched","edge_index":0,"distance_along_edge":0.05},{"lon":-3.345199,"lat":57.6444,"type":"matched","edge_index":0,"distance_along_edge":0.1},{"lon":-3.345199,"lat":57.6446,"type":"matched","edge_index":0,"distance_along_edge":0.149999},{"lon":-3.345199,"lat":57.6448,"type":"matched","edge_index":0,"distance_along_edge":0.199999},{"lon":-3.345199,"lat":57.645,"type":"matched","edge_index":0,"distance_along_edge":0.25},{"lon":-3.345199,"lat":57.6452,"type":"matched","edge_index":0,"distance_along_edge":0.3},{"lon":-3.345199,"lat":57.6454,"type":"matched","edge_index":0,"distance_along_edge":0.35},{"lon":-3.345199,"lat":57.6456,"type":"matched","edge_index":0,"distance_along_edge":0.4},{"lon":-3.345199,"lat":57.6458,"type":"matched","edge_index":0,"distance_along_edge":0.45},{"lon":-3.345199,"lat":57.646,"type":"matched","edge_index":0,"distance_along_edge":0.5},{"lon":-3.345199,"lat":57.6462,"type":"matched","edge_index":0,"distance_along_edge":0.55},{"lon":-3.345199,"lat":57.6464,"type":"matched","edge_index":0,"distance_along_edge":0.6},{"lon":-3.345199,"lat":57.6466,"type":"matched","edge_index":0,"distance_along_edge":0.65},{"lon":-3.345199,"lat":57.6468,"type":"matched","edge_index":0,"distance_along_edge":0.7},{"lon":-3.345199,"lat":57.647,"type":"matched","edge_index":0,"distance_along_edge":0.75},{"lon":-3.345199,"lat":57.6472,"type":"matched","edge_index":0,"distance_along_edge":0.8},{"lon":-3.345199,"lat":57.6474,"type":"matched","edge_index":0,"distance_along_edge":0.85},{"lon":-3.345199,"lat":57.6476,"type":"matched","edge_index":0,"distance_along_edge":0.9},{"lon":-3.345199,"lat":57.6478,"type":"matched","edge_index":0,"distance_along_edge":0.949999}]},"lead_in":{"units":"kilometers","shape":"_wp}lB~}mkE?_uC?_fC","edges":[{"speed_limit":48,"way_id":5001,"id":100689568,"end_shape_index":2,"begin_shape_index":0,"road_class":"primary","speed":48,"length":0.271,"target_percent_along":0.949,"names":["Test Road","A96"]}],"matched_points":[{"lon":-3.3505,"lat":57.6435,"type":"unmatched"},{"lon":-3.349999,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.0},{"lon":-3.34976,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.05},{"lon":-3.34952,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.1},{"lon":-3.34928,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.15},{"lon":-3.34904,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.2},{"lon":-3.3488,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.25},{"lon":-3.34856,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.3},{"lon":-3.34832,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.35},{"lon":-3.34808,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.4},{"lon":-3.34784,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.45},{"lon":-3.3476,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.499999},{"lon":-3.34736,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.55},{"lon":-3.34712,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.6},{"lon":-3.34688,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.65},{"lon":-3.34664,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.7},{"lon":-3.3464,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.75},{"lon":-3.34616,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.8},{"lon":-3.34592,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.85},{"lon":-3.34568,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.9},{"lon":-3.34544,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.95}]},"breakage":{"units":"kilometers","shape":"_wp}lB~}mkE?_hB","edges":[{"speed_limit":48,"way_id":5001,"id":100689568,"end_shape_index":1,"begin_shape_index":0,"road_class":"primary","speed":48,"length":0.1,"target_percent_along":0.349,"names":["Test Road","A96"]}],"matched_points":[{"lon":-3.349999,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.0},{"lon":-3.34976,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.05},{"lon":-3.34952,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.1},{"lon":-3.34928,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.15},{"lon":-3.34904,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.2},{"lon":-3.3488,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.25},{"lon":-3.34856,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.3},{"lon":-3.34832,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.35},{"lon":-3.4,"lat":57.9,"type":"unmatched"},{"lon":-3.4,"lat":57.9,"type":"unmatched"},{"lon":-3.4,"lat":57.9,"type":"unmatched"},{"lon":-3.4,"lat":57.9,"type":"unmatched"},{"lon":-3.4,"lat":57.9,"type":"unmatched"}]},"out_back":{"units":"kilometers","shape":"_wp}lB~}mkE?_uC?_{@?~M?~k@?~tC","edges":[{"speed_limit":48,"way_id":5001,"id":100689568,"end_shape_index":2,"begin_shape_index":0,"road_class":"primary","speed":48,"length":0.2,"target_percent_along":0.699,"names":["Test Road","A96"]},{"speed_limit":48,"way_id":5001,"id":26272,"end_shape_index":5,"begin_shape_index":3,"road_class":"primary","speed":48,"length":0.185,"source_percent_along":0.349,"names":["Test Road","A96"]}],"matched_points":[{"lon":-3.349999,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.0},{"lon":-3.34976,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.05},{"lon":-3.34952,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.1},{"lon":-3.34928,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.15},{"lon":-3.34904,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.2},{"lon":-3.3488,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.25},{"lon":-3.34856,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.3},{"lon":-3.34832,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.35},{"lon":-3.34808,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.4},{"lon":-3.34784,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.45},{"lon":-3.3476,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.499999},{"lon":-3.34736,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.55},{"lon":-3.34712,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.6},{"lon":-3.34688,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.65},{"lon":-3.34664,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.7},{"lon":-3.34664,"lat":57.648,"type":"unmatched"},{"lon":-3.34688,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.349999},{"lon":-3.34712,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.399999},{"lon":-3.34736,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.449999},{"lon":-3.3476,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.5},{"lon":-3.34784,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.549999},{"lon":-3.34808,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.599999},{"lon":-3.34832,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.649999},{"lon":-3.34856,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.699999},{"lon":-3.3488,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.749999},{"lon":-3.34904,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.799999},{"lon":-3.34928,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.849999},{"lon":-3.34952,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.899999},{"lon":-3.34976,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.949999},{"lon":-3.349999,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":1.0}]},"dense":{"units":"kilometers","shape":"_wp}lB~}mkE?{xB","edges":[{"speed_limit":48,"way_id":5001,"id":100689568,"end_shape_index":1,"begin_shape_index":0,"road_class":"primary","speed":48,"length":0.116,"target_percent_along":0.406,"names":["Test Road","A96"]}],"matched_points":[{"lon":-3.349999,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.0},{"lon":-3.34995,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.010416},{"lon":-3.3499,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.020833},{"lon":-3.34985,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.03125},{"lon":-3.3498,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.041666},{"lon":-3.34975,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.052083},{"lon":-3.3497,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.0625},{"lon":-3.34965,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.072916},{"lon":-3.3496,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.083333},{"lon":-3.34955,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.09375},{"lon":-3.3495,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.104166},{"lon":-3.34945,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.114583},{"lon":-3.3494,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.125},{"lon":-3.34935,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.135416},{"lon":-3.3493,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.145833},{"lon":-3.34925,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.15625},{"lon":-3.3492,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.166666},{"lon":-3.34915,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.177083},{"lon":-3.3491,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.1875},{"lon":-3.34905,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.197916},{"lon":-3.349,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.208333},{"lon":-3.34895,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.21875},{"lon":-3.3489,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.229166},{"lon":-3.34885,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.239583},{"lon":-3.3488,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.25},{"lon":-3.34875,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.260416},{"lon":-3.3487,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.270833},{"lon":-3.34865,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.28125},{"lon":-3.3486,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.291666},{"lon":-3.34855,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.302083},{"lon":-3.3485,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.3125},{"lon":-3.34845,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.322916},{"lon":-3.3484,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.333333},{"lon":-3.34835,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.34375},{"lon":-3.3483,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.354166},{"lon":-3.34825,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.364583},{"lon":-3.3482,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.375},{"lon":-3.34815,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.385416},{"lon":-3.3481,"lat":57.647999,"type":"interpolated","edge_index":0,"distance_along_edge":0.395833},{"lon":-3.34805,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.40625}]},"out_back_c1":{"units":"kilometers","shape":"_wp}lB~}mkE?_uC?_{@?~M?~k@??","edges":[{"speed_limit":48,"way_id":5001,"id":100689568,"end_shape_index":2,"begin_shape_index":0,"road_class":"primary","speed":48,"length":0.2,"target_percent_along":0.699,"names":["Test Road","A96"]},{"speed_limit":48,"way_id":5001,"id":26272,"end_shape_index":5,"begin_shape_index":3,"road_class":"primary","speed":48,"length":0.042,"source_percent_along":0.349,"target_percent_along":0.5,"names":["Test Road","A96"]}],"matched_points":[{"lon":-3.349999,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.0},{"lon":-3.34976,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.05},{"lon":-3.34952,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.1},{"lon":-3.34928,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.15},{"lon":-3.34904,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.2},{"lon":-3.3488,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.25},{"lon":-3.34856,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.3},{"lon":-3.34832,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.35},{"lon":-3.34808,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.4},{"lon":-3.34784,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.45},{"lon":-3.3476,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.499999},{"lon":-3.34736,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.55},{"lon":-3.34712,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.6},{"lon":-3.34688,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.65},{"lon":-3.34664,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.7},{"lon":-3.34664,"lat":57.648,"type":"unmatched"},{"lon":-3.34688,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.349999},{"lon":-3.34712,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.399999},{"lon":-3.34736,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.449999},{"lon":-3.3476,"lat":57.647999,"type":"matched","edge_index":1,"distance_along_edge":0.5}]},"out_back_c2":{"units":"kilometers","shape":"_wp}lB~zgkE?~k@?~tC","edges":[{"speed_limit":48,"way_id":5001,"id":26272,"end_shape_index":2,"begin_shape_index":0,"road_class":"primary","speed":48,"length":0.185,"source_percent_along":0.349,"names":["Test Road","A96"]}],"matched_points":[{"lon":-3.34688,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.349999},{"lon":-3.34712,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.399999},{"lon":-3.34736,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.449999},{"lon":-3.3476,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.5},{"lon":-3.34784,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.549999},{"lon":-3.34808,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.599999},{"lon":-3.34832,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.649999},{"lon":-3.34856,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.699999},{"lon":-3.3488,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.749999},{"lon":-3.34904,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.799999},{"lon":-3.34928,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.849999},{"lon":-3.34952,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.899999},{"lon":-3.34976,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":0.949999},{"lon":-3.349999,"lat":57.647999,"type":"matched","edge_index":0,"distance_along_edge":1.0}]}}""")


def _fixture(name: str) -> dict:
    return json.loads(json.dumps(_FIXTURES[name]))


def _transport(*responses):
    queue = [_fixture(name) if isinstance(name, str) else name for name in responses]

    class Stub(httpx.AsyncBaseTransport):
        def __init__(self):
            self.payloads: list[dict] = []

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.payloads.append(json.loads(request.content.decode()))
            return httpx.Response(200, json=queue.pop(0))

    return Stub()


def _points(n: int, lon0: float = LON0, step: float = 0.00024, dt: int = 4,
            speed: float = 13.4, lat: float = LAT0) -> list[dict]:
    return [
        {
            "ts_utc": T0 + i * dt,
            "lat": lat,
            "lon": lon0 + i * step,
            "accuracy_m": 6.0,
            "speed_mps": speed,
            "bearing_deg": 90.0,
            "activity": "automotive",
        }
        for i in range(n)
    ]


def _options(transport, **extra) -> dict:
    options = {"valhalla_url": "http://valhalla.test", "http_transport": transport}
    options.update(extra)
    return options


# ---------------------------------------------------------------------------
# Units, distance and partial-edge trimming
# ---------------------------------------------------------------------------
async def test_response_units_echo_must_be_kilometres():
    transport = _transport("same_edge")
    result = await matching.match_trip(_points(13, lon0=-3.3490), _options(transport))
    assert transport.payloads[0]["units"] == "kilometers"
    assert result["trip"]["road_distance_m"] == pytest.approx(171.0, abs=1.0)


async def test_miles_response_is_rejected_not_mixed():
    response = _fixture("same_edge")
    response["units"] = "miles"
    with pytest.raises(matching.MatchingError):
        await matching.match_trip(_points(13, lon0=-3.3490), _options(_transport(response)))


async def test_partial_edge_length_not_double_trimmed():
    """Real Valhalla returns ``length`` already trimmed (source 0.208 -> target 0.808).

    The input spans ~171 m; the partial-edge trim in the plan prose would reduce
    ``0.171 * (0.808 - 0.208)`` to 103 m (and a distance_along_edge-based trim
    to ~18 m). Valhalla's own trimmed length (171 m) is the correct answer.
    """
    points = _points(13, lon0=-3.3490)
    truth = sum(
        haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
        for a, b in zip(points, points[1:])
    )
    result = await matching.match_trip(points, _options(_transport("same_edge")))
    edge = result["edges"][0]
    assert edge["length_m"] == pytest.approx(171.0, abs=1.0)
    assert result["trip"]["road_distance_m"] == pytest.approx(truth, abs=2.0)
    # distance_along_edge is a fraction of the full edge, not of edge.length.
    assert result["points"][0]["speed_limit_mph"] == 30.0


async def test_junction_splits_same_way_and_sums_both_directed_edges():
    points = _points(38)
    truth = sum(
        haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
        for a, b in zip(points, points[1:])
    )
    result = await matching.match_trip(points, _options(_transport("cross_full")))
    assert [e["way_id"] for e in result["edges"]] == ["5001", "5001"]
    assert [e["seq"] for e in result["edges"]] == [0, 1]
    assert [e["length_m"] for e in result["edges"]] == [
        pytest.approx(286.0, abs=1.0),
        pytest.approx(243.0, abs=1.0),
    ]
    assert result["trip"]["road_distance_m"] == pytest.approx(truth, abs=2.0)
    assert result["trip"]["match_confidence"] == 1.0


# ---------------------------------------------------------------------------
# Polyline6 and shape indices
# ---------------------------------------------------------------------------
async def test_polyline6_is_precision_6_and_matches_valhalla_shape():
    transport = _transport("cross_full")
    result = await matching.match_trip(_points(38), _options(transport))
    polyline = result["trip"]["matched_polyline6"]
    assert isinstance(polyline, str) and polyline
    decoded = matching._decode_polyline6(polyline, precision=6)
    expected = matching._decode_polyline6(_fixture("cross_full")["shape"], precision=6)
    assert decoded == expected
    # Precision 5 would put the coordinates tens of metres off.
    wrong = matching._decode_polyline6(polyline, precision=5)
    assert abs(wrong[0][0] - decoded[0][0]) > 1.0
    assert -3.36 < decoded[0][1] < -3.34
    assert result["edges"][0]["begin_shape_idx"] == 0
    assert result["edges"][-1]["end_shape_idx"] == len(decoded) - 1
    assert result["edges"][0]["end_shape_idx"] == result["edges"][1]["begin_shape_idx"]


# ---------------------------------------------------------------------------
# Chunk stitching
# ---------------------------------------------------------------------------
async def test_chunk_stitch_unions_partial_edge_on_directed_id():
    """chunk1 covers points 0..23, chunk2 points 19..37 on the same way_id.

    Stitching on ``way_id`` dropped the second chunk's tail (328 m vs 529 m
    truth). The directed ``edge.id`` for the shared partial edge unions the
    spans to the full 286 + 243 m.
    """
    points = _points(38)
    truth = sum(
        haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
        for a, b in zip(points, points[1:])
    )
    transport = _transport("chunk1", "chunk2")
    result = await matching.match_trip(
        points,
        _options(
            transport,
            chunk_points=24,
            chunk_overlap=5,
            single_chunk_points=10,
        ),
    )
    assert len(transport.payloads) == 2
    assert [len(p["shape"]) for p in transport.payloads] == [24, 19]
    assert result["trip"]["road_distance_m"] == pytest.approx(529.0, abs=2.0)
    assert result["trip"]["road_distance_m"] == pytest.approx(truth, abs=2.0)
    assert [e["length_m"] for e in result["edges"]] == [
        pytest.approx(286.0, abs=1.0),
        pytest.approx(243.0, abs=1.0),
    ]
    assert [e["way_id"] for e in result["edges"]] == ["5001", "5001"]
    assert result["edges"][0]["end_shape_idx"] == result["edges"][1]["begin_shape_idx"]
    assert len(result["points"]) == 38


async def test_chunk_stitch_out_and_back_keeps_both_directions():
    """The same way_id is traversed forwards then backwards (directed edge 26272)."""
    points = _points(15) + [
        {
            **p,
            "ts_utc": T0 + 600 + i * 4,
            "lon": LON0 + 0.00336 - i * 0.00024,
            "bearing_deg": 270.0,
        }
        for i, p in enumerate(_points(15))
    ]
    transport = _transport("out_back_c1", "out_back_c2")
    result = await matching.match_trip(
        points,
        _options(
            transport,
            chunk_points=20,
            chunk_overlap=4,
            single_chunk_points=10,
        ),
    )
    assert [len(p["shape"]) for p in transport.payloads] == [20, 14]
    # The northbound edge (id 100689568) and the southbound edge (id 26272)
    # share way_id 5001; the shared southbound partial edge must be unioned.
    assert len(result["edges"]) == 2
    assert [e["road_name"] for e in result["edges"]] == ["Test Road", "Test Road"]
    assert result["edges"][0]["length_m"] == pytest.approx(200.0, abs=2.0)
    assert result["edges"][1]["length_m"] == pytest.approx(185.0, abs=2.0)
    assert result["trip"]["road_distance_m"] == pytest.approx(385.0, abs=2.0)


async def test_way_id_fallback_stitches_id_less_stub():
    def edge(way_id, length_km, b, e, name="A96"):
        return {
            "names": [name],
            "length": length_km,
            "speed_limit": 48,
            "speed": 48,
            "road_class": "primary",
            "way_id": way_id,
            "begin_shape_index": b,
            "end_shape_index": e,
        }

    from backend.geo import encode_polyline6

    def response(n, edges):
        shape = [[LAT0, LON0 + i * 0.00024] for i in range(n)]
        return {
            "shape": encode_polyline6(shape),
            "edges": edges,
            "matched_points": [
                {"lat": lat, "lon": lon, "type": "matched", "edge_index": 0,
                 "distance_along_edge": 0.5}
                for lat, lon in shape
            ],
        }

    first = response(8, [edge(5001, 0.2, 0, 2), edge(5002, 0.1, 2, 7, "B9010")])
    second = response(8, [edge(5002, 0.1, 0, 5, "B9010"), edge(5003, 0.15, 5, 7, "C1")])
    result = await matching.match_trip(
        _points(14),
        _options(_transport(first, second), chunk_points=8, chunk_overlap=2,
                 single_chunk_points=5),
    )
    assert [e["way_id"] for e in result["edges"]] == ["5001", "5002", "5003"]


# ---------------------------------------------------------------------------
# Confidence, interpolation and unmatched lead-in
# ---------------------------------------------------------------------------
async def test_confidence_counts_interpolated_points_as_matched():
    result = await matching.match_trip(
        _points(40, step=0.00005, dt=3), _options(_transport("dense"))
    )
    raw = _fixture("dense")["matched_points"]
    assert sum(1 for m in raw if m["type"] == "interpolated") == 29
    assert result["trip"]["match_confidence"] == 1.0
    assert result["trip"]["matched_polyline6"]


async def test_confidence_drops_only_unmatched_and_honours_threshold():
    points = _points(8) + [
        {"ts_utc": T0 + 32 + i * 4, "lat": 57.9, "lon": -3.4,
         "accuracy_m": 6.0, "speed_mps": 13.4, "activity": "automotive"}
        for i in range(5)
    ]
    result = await matching.match_trip(points, _options(_transport("breakage")))
    assert result["trip"]["match_confidence"] == pytest.approx(8 / 13, abs=0.002)

    strict = await matching.match_trip(
        points, _options(_transport("breakage"), low_confidence=0.7)
    )
    assert strict["trip"]["match_confidence"] == pytest.approx(8 / 13, abs=0.002)
    assert strict["trip"]["matched_polyline6"] is None


async def test_unmatched_lead_in_becomes_geojson_connector():
    points = [
        {"ts_utc": T0, "lat": LAT0 - 0.0045, "lon": LON0 - 0.0005,
         "accuracy_m": 6.0, "speed_mps": 13.4, "activity": "automotive"}
    ] + [
        {"ts_utc": T0 + 4 * (i + 1), "lat": LAT0, "lon": LON0 + i * 0.00024,
         "accuracy_m": 6.0, "speed_mps": 13.4, "activity": "automotive"}
        for i in range(20)
    ]
    result = await matching.match_trip(points, _options(_transport("lead_in")))
    connector = result["trip"]["lead_in_geojson"]
    assert connector["type"] == "LineString"
    lon, lat = connector["coordinates"][0]
    assert lon == pytest.approx(LON0 - 0.0005, abs=1e-6)
    assert lat == pytest.approx(LAT0 - 0.0045, abs=1e-6)
    # Ends on the snapped road point, in GeoJSON [lon, lat] order.
    elon, elat = connector["coordinates"][-1]
    assert elon == pytest.approx(LON0, abs=1e-4)
    assert elat == pytest.approx(LAT0, abs=1e-4)
    assert result["trip"]["match_confidence"] == pytest.approx(20 / 21, abs=0.002)


async def test_speed_limit_inferred_when_osm_limit_absent():
    points = [
        {"ts_utc": T0 + i * 4, "lat": LAT0 - 0.004 + i * 0.0002,
         "lon": LON0 + 0.0048, "accuracy_m": 6.0, "speed_mps": 8.0,
         "activity": "automotive"}
        for i in range(20)
    ]
    result = await matching.match_trip(points, _options(_transport("residential")))
    edge = result["edges"][0]
    assert edge["road_name"] == "Junction Street"
    # speed_limit absent; Valhalla's inferred 35 km/h maps to the 20 mph band.
    assert edge["speed_limit_source"] == "inferred"
    assert edge["speed_limit_mph"] == 20
    assert result["points"][0]["speed_limit_mph"] == 20


async def test_matched_points_accept_top_level_lat_lon_and_numeric_type_enum():
    response = _fixture("same_edge")
    for item in response["matched_points"]:
        item["type"] = 2  # meili::MatchResult::Type::kMatched
    result = await matching.match_trip(
        _points(13, lon0=-3.3490), _options(_transport(response))
    )
    assert result["trip"]["match_confidence"] == 1.0
    assert result["trip"]["matched_polyline6"]


# ---------------------------------------------------------------------------
# Default options
# ---------------------------------------------------------------------------
async def test_default_options_work_without_explicit_tuning_keys():
    transport = _transport("same_edge")
    result = await matching.match_trip(_points(13, lon0=-3.3490),
                                       _options(transport))
    assert result["trip"]["road_distance_m"] > 0
    payload = transport.payloads[0]
    assert payload["trace_options"] == {
        "gps_accuracy": 10.0,
        "search_radius": 45.0,
        "breakage_distance": 2000.0,
        "interpolation_distance": 10.0,
        "turn_penalty_factor": 200,
    }
    assert payload["costing"] == "auto"
    assert payload["shape_match"] == "map_snap"
    assert payload["use_timestamps"] is True
    assert "edge.id" in payload["filters"]["attributes"]


async def test_live_match_default_options():
    points = _points(13, lon0=-3.3490)
    updates = await matching.live_match(points, _options(_transport("same_edge")))
    assert updates["last_road_name"] == "Test Road"
    assert updates["speed_limit_mph"] == 30.0
    assert updates["last_bearing"] == pytest.approx(90.0, abs=1.0)
    assert updates["trail"]
    lon, lat = updates["trail"][-1]
    assert lon == pytest.approx(-3.34612, abs=1e-4)
    assert lat == pytest.approx(57.647999, abs=1e-4)
