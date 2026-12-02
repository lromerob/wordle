"""Base/ephemeral regression tests: real validators, mocked Azure CLI boundary only."""
import copy
import socket
import unittest
from unittest.mock import patch
import azure_supervised as ops
import test_azure_readiness as fixtures


class BaseInfrastructureTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ReadinessTests(); fixture.setUp(); self.values = fixture.values
        self.prefix = "/subscriptions/" + self.values["subscription_id"] + "/resourceGroups/"
        self.principal = "44444444-4444-4444-8444-444444444444"
        self.group = {"id": self.prefix + self.values["resource_group_name"], "location": "swedencentral"}
        self.identity = {"id": self.prefix + "rg-wordle-state/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-wordle-aks",
                         "location": "swedencentral", "tenantId": self.values["tenant_id"], "principalId": self.principal}
        self.rows = []; self.node_exists = False
        self.guard = patch.object(socket.socket, "connect", side_effect=AssertionError("Network forbidden"))
        self.guard.start(); self.addCleanup(self.guard.stop)

    def azure(self, *args):
        if args[:2] == ("group", "show"): return self.group
        if args[:2] == ("identity", "show"): return self.identity
        if args[:2] == ("group", "exists"): return self.node_exists
        if args[:2] == ("resource", "list"): return self.rows
        raise AssertionError("Unexpected Azure operation")

    def test_persistent_base_is_not_a_deployment(self):
        with patch.object(ops, "az", side_effect=self.azure):
            self.assertEqual(ops.base_resources(self.values)["principalId"], self.principal)
            self.assertEqual(ops.inventory(self.values), [])
        self.assertNotIn("azurerm_resource_group.wordle", ops.ADDRESSES)
        self.assertNotIn("azurerm_user_assigned_identity.aks", ops.ADDRESSES)

    def test_missing_required_base_rejected(self):
        for missing in ("group", "identity"):
            def azure(*args):
                if args[0] == missing: raise ValueError("Missing administrative base")
                return self.azure(*args)
            with self.subTest(missing=missing), patch.object(ops, "az", side_effect=azure), self.assertRaises(ValueError):
                ops.base_resources(self.values)

    def test_wrong_base_region_tenant_and_identity_rejected(self):
        for field in ("location", "tenantId", "id"):
            original = self.identity[field]; self.identity[field] = "wrong"
            with self.subTest(field=field), patch.object(ops, "az", side_effect=self.azure), self.assertRaises(ValueError):
                ops.base_resources(self.values)
            self.identity[field] = original

    def test_ephemeral_residual_in_academic_or_node_group_detected(self):
        self.node_exists = True
        for name in (self.values["resource_group_name"], self.values["node_resource_group_name"]):
            def azure(*args):
                if args[:2] == ("resource", "list"): return [{"id":self.prefix+name+"/providers/Microsoft.Compute/disks/residual"}] if args[3] == name else []
                return self.azure(*args)
            with patch.object(ops, "az", side_effect=azure): self.assertEqual(len(ops.inventory(self.values)), 1)

    def test_managed_base_rejected_for_create_and_destroy(self):
        for address in ("azurerm_resource_group.wordle", "azurerm_user_assigned_identity.aks"):
            for intent in ("deploy", "destroy"):
                plan={"resource_changes":[{"address":address,"mode":"managed","change":{"actions":["no-op"],"after":{},"before":{}}}]}
                with self.subTest(address=address,intent=intent), self.assertRaises(ValueError): ops.check_plan(plan,intent,self.values)

    def test_base_data_sources_and_ephemeral_plan_allowed(self):
        plan={"resource_changes":[{"address":a,"mode":"data","change":{"actions":["read"]}} for a in
              ("data.azurerm_resource_group.wordle","data.azurerm_user_assigned_identity.aks")]}
        ops.check_plan(plan,"deploy",self.values)
        plan["resource_changes"].append({"address":"data.azurerm_resource_group.foreign","mode":"data","change":{"actions":["read"]}})
        with self.assertRaises(ValueError): ops.check_plan(plan,"deploy",self.values)

    def test_network_assignment_exact_principal_role_scope_create_and_destroy(self):
        role={"scope":self.prefix+self.values["resource_group_name"]+"/providers/Microsoft.Network/virtualNetworks/vnet-wordle-academic/subnets/snet-aks",
              "principal_id":self.principal,"role_definition_id":"/subscriptions/"+self.values["subscription_id"]+"/providers/Microsoft.Authorization/roleDefinitions/4d97b98b-1d4f-4787-a291-c67834d212e7"}
        for intent,action,key in (("deploy","create","after"),("destroy","delete","before")):
            plan={"resource_changes":[{"address":"azurerm_role_assignment.aks_network","change":{"actions":[action],key:copy.deepcopy(role)}}]}
            ops.check_plan(plan,intent,self.values,self.principal)
            for field in ("scope","principal_id","role_definition_id"):
                plan["resource_changes"][0]["change"][key][field]="wrong"
                with self.assertRaises(ValueError): ops.check_plan(plan,intent,self.values,self.principal)
                plan["resource_changes"][0]["change"][key][field]=role[field]

    def test_role_ids_and_dependency_chain_are_plan_known(self):
        import re
        source = (ops.TF / "main.tf").read_text()
        role = re.search(r'resource "azurerm_role_assignment" "aks_network" \{(.*?)\n\}', source, re.S).group(1)
        self.assertIn('scope', role)
        self.assertIn('/subscriptions/${var.subscription_id}/resourceGroups/${var.resource_group_name}/providers/Microsoft.Network/virtualNetworks/${var.vnet_name}/subnets/${var.subnet_name}', role)
        self.assertIn('/subscriptions/${var.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/4d97b98b-1d4f-4787-a291-c67834d212e7', role)
        self.assertNotIn('role_definition_name', role)
        self.assertRegex(role, r'depends_on\s*=\s*\[azurerm_subnet.aks\]')
        self.assertRegex(source, r'virtual_network_name\s*=\s*azurerm_virtual_network.wordle.name')
        self.assertRegex(source, r'depends_on\s*=\s*\[azurerm_role_assignment.aks_network\]')
        managed = set(re.findall(r'resource "([^"\n]+)" "([^"\n]+)"', source))
        self.assertEqual({a+"."+b for a,b in managed}, ops.ADDRESSES)
        self.assertEqual(set(re.findall(r'data "([^"\n]+)" "([^"\n]+)"', source)),
                         {("azurerm_resource_group","wordle"),("azurerm_user_assigned_identity","aks")})

if __name__ == "__main__": unittest.main()
