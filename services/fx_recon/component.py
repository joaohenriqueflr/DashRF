"""Dash interface to the locally served React workspace."""

from dash.development.base_component import Component


class Workspace(Component):
    _namespace = "fx_recon"
    _type = "Workspace"
    _children_props = []
    _base_nodes = ["children"]

    def __init__(self, id, flow_script, flow_style, children):
        self._prop_names = ["id", "children", "flow_script", "flow_style", "model", "action", "receipt"]
        self._valid_wildcard_attributes = []
        self.available_properties = self._prop_names
        self.available_wildcard_properties = []
        super().__init__(id=id, flow_script=flow_script, flow_style=flow_style, children=children)
