# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils.nestedset import rebuild_tree

from crm.api.activities import get_activities
from crm.permissions.org_hierarchy import (
	SKIP_HOOK,
	get_deal_permission_query_conditions,
	get_lead_permission_query_conditions,
	has_deal_permission,
	has_lead_permission,
	hierarchy_enabled,
	org_hierarchy_skipped,
)
from crm.tests import CRMTestCase as FrappeTestCase

TEST_USERS = ("manager@hier.test", "rep1@hier.test", "rep2@hier.test", "outsider@hier.test")


class TestOrgHierarchy(FrappeTestCase):
	"""
	Hierarchy structure used in tests:
	  manager@hier.test  (root)
	  ├── rep1@hier.test
	  └── rep2@hier.test
	  outsider@hier.test  (not in the hierarchy)
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# Create test users
		make_user("manager@hier.test", roles=["Sales Manager"])
		make_user("rep1@hier.test", roles=["Sales User"])
		make_user("rep2@hier.test", roles=["Sales User"])
		make_user("outsider@hier.test", roles=["Sales User"])

		# Build hierarchy
		mgr = make_hierarchy_node("manager@hier.test", is_group=1)
		make_hierarchy_node("rep1@hier.test", reports_to=mgr.name)
		make_hierarchy_node("rep2@hier.test", reports_to=mgr.name)
		rebuild_tree("CRM Sales Hierarchy")

		settings = frappe.get_single("FCRM Settings")
		settings.enable_sales_hierarchy = 1
		settings.save(ignore_permissions=True)

		# Persist the fixtures as a baseline. Inserting CRM Lead/Deal commits
		# (after_insert assigns/shares the record), so per-test isolation relies
		# on explicit cleanup rather than a rollback.
		frappe.db.commit()  # nosemgrep: fixtures must persist across the committing after_insert hooks

	@classmethod
	def tearDownClass(cls):
		delete_test_documents()
		for email in TEST_USERS:
			frappe.db.delete("CRM Sales Hierarchy", {"user": email})
			frappe.delete_doc("User", email, force=True, ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: persist teardown cleanup of committed fixtures
		super().tearDownClass()

	def tearDown(self):
		delete_test_documents()
		frappe.db.commit()  # nosemgrep: persist per-test cleanup of committed fixtures

	# ------------------------------------------------------------------
	# hierarchy_enabled
	# ------------------------------------------------------------------

	def test_hierarchy_is_enabled(self):
		self.assertTrue(hierarchy_enabled())

	# ------------------------------------------------------------------
	# Lead permissions -- owner-based
	# ------------------------------------------------------------------

	def test_owner_can_read_own_lead(self):
		lead = make_lead("rep1@hier.test")
		self.assertTrue(has_lead_permission(lead, "read", "rep1@hier.test"))

	def test_manager_can_read_direct_report_lead(self):
		lead = make_lead("rep1@hier.test")
		self.assertTrue(has_lead_permission(lead, "read", "manager@hier.test"))

	def test_manager_can_read_any_report_lead(self):
		lead = make_lead("rep2@hier.test")
		self.assertTrue(has_lead_permission(lead, "read", "manager@hier.test"))

	def test_sibling_cannot_read_peer_lead(self):
		lead = make_lead("rep1@hier.test")
		self.assertFalse(has_lead_permission(lead, "read", "rep2@hier.test"))

	def test_outsider_cannot_read_team_lead(self):
		lead = make_lead("rep1@hier.test")
		self.assertFalse(has_lead_permission(lead, "read", "outsider@hier.test"))

	def test_administrator_always_has_permission(self):
		lead = make_lead("rep1@hier.test")
		self.assertTrue(has_lead_permission(lead, "read", "Administrator"))

	def test_sales_user_can_create_lead(self):
		new_lead = frappe.get_doc({"doctype": "CRM Lead", "lead_owner": "rep1@hier.test"})
		self.assertTrue(has_lead_permission(new_lead, "create", "rep1@hier.test"))

	# ------------------------------------------------------------------
	# Lead permissions -- ToDo-based
	# ------------------------------------------------------------------

	def test_direct_assignee_can_read_lead(self):
		lead = make_lead("rep1@hier.test")
		assign_todo("CRM Lead", lead.name, "outsider@hier.test")
		self.assertTrue(has_lead_permission(lead, "read", "outsider@hier.test"))

	def test_cancelled_todo_does_not_grant_access(self):
		lead = make_lead("rep1@hier.test")
		assign_todo("CRM Lead", lead.name, "outsider@hier.test", status="Cancelled")
		self.assertFalse(has_lead_permission(lead, "read", "outsider@hier.test"))

	def test_manager_can_read_lead_assigned_to_report(self):
		lead = make_lead("outsider@hier.test")
		assign_todo("CRM Lead", lead.name, "rep1@hier.test")
		self.assertTrue(has_lead_permission(lead, "read", "manager@hier.test"))

	# ------------------------------------------------------------------
	# Deal permissions
	# ------------------------------------------------------------------

	def test_manager_can_read_report_deal(self):
		deal = make_deal("rep2@hier.test")
		self.assertTrue(has_deal_permission(deal, "read", "manager@hier.test"))

	def test_peer_cannot_read_sibling_deal(self):
		deal = make_deal("rep2@hier.test")
		self.assertFalse(has_deal_permission(deal, "read", "rep1@hier.test"))

	# ------------------------------------------------------------------
	# Deal activities
	# ------------------------------------------------------------------

	def test_deal_activities_skip_lead_the_user_cannot_read(self):
		lead = make_lead("rep2@hier.test")
		deal = make_deal("rep1@hier.test")
		frappe.db.set_value("CRM Deal", deal.name, "lead", lead.name)

		frappe.set_user("rep1@hier.test")
		try:
			activities, calls, notes, tasks, attachments = get_activities(deal.name)
		finally:
			frappe.set_user("Administrator")

		# the deal's own timeline loads instead of the lead check failing the call
		self.assertTrue(any(a["activity_type"] == "creation" for a in activities))

		# the lead's history stays hidden
		self.assertEqual(calls, [])
		self.assertEqual(notes, [])
		self.assertEqual(tasks, [])
		self.assertEqual(attachments, [])

	# ------------------------------------------------------------------
	# Permission query conditions
	# ------------------------------------------------------------------

	def test_query_conditions_empty_for_administrator(self):
		self.assertFalse(get_lead_permission_query_conditions("Administrator"))

	def test_query_conditions_non_empty_for_regular_user(self):
		self.assertTrue(get_lead_permission_query_conditions("rep1@hier.test"))

	def test_report_with_child_table_field_does_not_raise(self):
		make_lead("rep1@hier.test")
		self.assertTrue(get_lead_permission_query_conditions("rep1@hier.test"))
		frappe.set_user("rep1@hier.test")
		try:
			frappe.get_list(
				"CRM Lead",
				fields=["name", "`tabCRM Products`.`amount`"],
				limit_page_length=5,
			)
		finally:
			frappe.set_user("Administrator")

	# ------------------------------------------------------------------
	# Hierarchy disabled
	# ------------------------------------------------------------------

	def test_hierarchy_disabled_sales_user_still_restricted_to_own(self):
		settings = frappe.get_single("FCRM Settings")
		settings.enable_sales_hierarchy = 0
		settings.save(ignore_permissions=True)
		try:
			lead = make_lead("rep1@hier.test")
			# Sales User default: cannot read another user's lead even when feature is off
			self.assertFalse(has_lead_permission(lead, "read", "outsider@hier.test"))
			# Sales Manager default: sees everything when feature is off
			self.assertTrue(has_lead_permission(lead, "read", "manager@hier.test"))
		finally:
			settings.enable_sales_hierarchy = 1
			settings.save(ignore_permissions=True)

	def test_query_conditions_when_hierarchy_disabled(self):
		settings = frappe.get_single("FCRM Settings")
		settings.enable_sales_hierarchy = 0
		settings.save(ignore_permissions=True)
		try:
			# Sales User still gets a filter (own + assigned)
			self.assertTrue(get_lead_permission_query_conditions("rep1@hier.test"))
			# Sales Manager has no filter (sees everything)
			self.assertFalse(get_lead_permission_query_conditions("manager@hier.test"))
		finally:
			settings.enable_sales_hierarchy = 1
			settings.save(ignore_permissions=True)

	# ------------------------------------------------------------------
	# Combining with other apps' conditions
	# ------------------------------------------------------------------

	def test_query_conditions_are_bracketed(self):
		for user in ("rep1@hier.test", "manager@hier.test"):
			cond = get_lead_permission_query_conditions(user)
			self.assertTrue(cond.startswith("(") and cond.endswith(")"), cond)
			self.assertTrue(get_deal_permission_query_conditions(user).startswith("("))

	def test_another_apps_condition_applies_to_the_whole_condition(self):
		# Frappe joins every app's condition with a bare " and ". Unbracketed,
		# "owner = me or assigned to me" and another app's condition became
		# "owner = me or (assigned to me and theirs)", so a lead the user owns
		# escaped the other app's condition altogether.
		lead = make_lead("rep1@hier.test")
		ours = get_lead_permission_query_conditions("rep1@hier.test")
		theirs = "`tabCRM Lead`.`first_name` = 'Nobody'"
		rows = frappe.db.sql(
			f"select name from `tabCRM Lead` where {ours} and {theirs} and name = %s", lead.name
		)
		self.assertFalse(rows)

	# ------------------------------------------------------------------
	# Opting a doctype out (crm_skip_org_hierarchy hook)
	# ------------------------------------------------------------------

	def test_no_opt_out_by_default(self):
		with skip_org_hierarchy():
			self.assertFalse(org_hierarchy_skipped("CRM Lead"))
			lead = make_lead("rep1@hier.test")
			self.assertFalse(has_lead_permission(lead, "read", "outsider@hier.test"))
			self.assertTrue(get_lead_permission_query_conditions("outsider@hier.test"))

	def test_without_the_hook_rules_are_unchanged(self):
		# Sites whose apps do not declare the hook get exactly the condition
		# they got before it existed (now in brackets) and the same answers.
		lead = make_lead("rep1@hier.test")
		assign_todo("CRM Lead", lead.name, "outsider@hier.test")
		with skip_org_hierarchy():
			Lead = frappe.qb.DocType("CRM Lead")
			Todo = frappe.qb.DocType("ToDo").as_("_todo")
			before = (Lead.lead_owner == "outsider@hier.test") | Lead.name.isin(
				frappe.qb.from_(Todo)
				.select(Todo.reference_name)
				.where(
					(Todo.reference_type == "CRM Lead")
					& (Todo.status != "Cancelled")
					& (Todo.allocated_to == "outsider@hier.test")
				)
			)
			before_sql = before.get_sql(with_namespace=True, quote_char="`", secondary_quote_char="'")
			self.assertEqual(get_lead_permission_query_conditions("outsider@hier.test"), f"({before_sql})")
			self.assertEqual(get_lead_permission_query_conditions("Administrator"), "")

			self.assertIs(has_lead_permission(lead, "read", "rep1@hier.test"), True)
			self.assertIs(has_lead_permission(lead, "read", "manager@hier.test"), True)
			self.assertIs(has_lead_permission(lead, "read", "outsider@hier.test"), True)
			self.assertIs(has_lead_permission(lead, "read", "rep2@hier.test"), False)

			frappe.set_user("rep2@hier.test")
			try:
				names = frappe.get_list("CRM Lead", filters={"name": lead.name}, pluck="name")
			finally:
				frappe.set_user("Administrator")
			self.assertEqual(names, [])

	def test_opted_out_doctype_has_no_condition(self):
		with skip_org_hierarchy("CRM Lead"):
			self.assertEqual(get_lead_permission_query_conditions("outsider@hier.test"), "")
			self.assertEqual(get_lead_permission_query_conditions("rep1@hier.test"), "")

	def test_opted_out_doctype_is_allowed_not_vetoed(self):
		lead = make_lead("rep1@hier.test")
		with skip_org_hierarchy("CRM Lead"):
			# True, not None: Frappe takes a falsy has_permission answer as a denial.
			self.assertIs(has_lead_permission(lead, "read", "outsider@hier.test"), True)
			self.assertIs(has_lead_permission(lead, "write", "rep2@hier.test"), True)

	def test_opted_out_doctype_is_listed_for_everyone(self):
		lead = make_lead("rep1@hier.test")
		with skip_org_hierarchy("CRM Lead"):
			frappe.set_user("outsider@hier.test")
			try:
				names = frappe.get_list("CRM Lead", filters={"name": lead.name}, pluck="name")
			finally:
				frappe.set_user("Administrator")
		self.assertEqual(names, [lead.name])

	def test_opt_out_is_per_doctype(self):
		deal = make_deal("rep2@hier.test")
		with skip_org_hierarchy("CRM Lead"):
			self.assertFalse(has_deal_permission(deal, "read", "rep1@hier.test"))
			self.assertTrue(get_deal_permission_query_conditions("rep1@hier.test"))


@contextmanager
def skip_org_hierarchy(*doctypes):
	"""As if an installed app declared `crm_skip_org_hierarchy = [*doctypes]`
	(or, with none given, as if no app declared it)."""
	real_get_hooks = frappe.get_hooks

	def get_hooks(hook=None, *args, **kwargs):
		if hook == SKIP_HOOK:
			return list(doctypes)
		return real_get_hooks(hook, *args, **kwargs)

	with patch.object(frappe, "get_hooks", get_hooks):
		yield


def delete_test_documents():
	"""Remove leads/deals/assignments created by the test users."""
	frappe.db.delete("ToDo", {"allocated_to": ("in", TEST_USERS)})
	frappe.db.delete("CRM Deal", {"deal_owner": ("in", TEST_USERS)})
	frappe.db.delete("CRM Lead", {"lead_owner": ("in", TEST_USERS)})


def make_user(email, roles=None):
	if frappe.db.exists("User", email):
		return frappe.get_doc("User", email)
	u = frappe.get_doc(
		{
			"doctype": "User",
			"email": email,
			"first_name": email.split("@")[0],
			"send_welcome_email": 0,
		}
	).insert(ignore_permissions=True)
	for role in roles or []:
		u.add_roles(role)
	return u


def make_hierarchy_node(user, reports_to=None, is_group=0):
	existing = frappe.db.get_value("CRM Sales Hierarchy", {"user": user}, "name")
	if existing:
		return frappe.get_doc("CRM Sales Hierarchy", existing)
	return frappe.get_doc(
		{
			"doctype": "CRM Sales Hierarchy",
			"user": user,
			"reports_to": reports_to,
			"is_group": is_group,
		}
	).insert(ignore_permissions=True)


def make_lead(owner_email):
	doc = frappe.get_doc({"doctype": "CRM Lead", "lead_owner": owner_email, "first_name": "Test"})
	doc.flags.ignore_mandatory = True
	return doc.insert(ignore_permissions=True)


def make_deal(owner_email):
	doc = frappe.get_doc({"doctype": "CRM Deal", "deal_owner": owner_email, "organization": "Test Org"})
	doc.flags.ignore_mandatory = True
	doc.flags.ignore_links = True
	return doc.insert(ignore_permissions=True)


def assign_todo(doctype, docname, allocated_to, status="Open"):
	return frappe.get_doc(
		{
			"doctype": "ToDo",
			"reference_type": doctype,
			"reference_name": docname,
			"allocated_to": allocated_to,
			"status": status,
			"description": f"Test assignment to {allocated_to}",
		}
	).insert(ignore_permissions=True)
