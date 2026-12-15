# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.utils.caching import request_cache

_OWNER_FIELD = {
	"CRM Lead": "lead_owner",
	"CRM Deal": "deal_owner",
}


#: An app that brings its own record-level rules for a doctype lists it in its
#: hooks.py, e.g. `crm_skip_org_hierarchy = ["CRM Lead", "CRM Deal"]`, and these
#: rules then stand aside for that doctype: no query condition and no veto.
#: Frappe ANDs every app's `permission_query_conditions` and lets any app's
#: `has_permission` deny, so without this an app's own rules can only ever
#: narrow what this module already allows. Sites whose apps do not declare the
#: hook keep the behaviour below unchanged.
SKIP_HOOK = "crm_skip_org_hierarchy"


def hierarchy_enabled() -> bool:
	return bool(frappe.db.get_single_value("FCRM Settings", "enable_sales_hierarchy"))


def org_hierarchy_skipped(doctype: str) -> bool:
	"""Whether an installed app has opted `doctype` out of these rules."""
	skipped = set(frappe.get_hooks(SKIP_HOOK) or [])
	return doctype in skipped


def _permission_query_conditions(user: str | None, doctype: str):
	if org_hierarchy_skipped(doctype):
		return ""

	if not user:
		user = frappe.session.user

	if user == "Administrator":
		return ""

	roles = frappe.get_roles(user)
	if "System Manager" in roles:
		return ""

	in_tree = hierarchy_enabled() and _in_hierarchy(user)

	# Sales Manager outside the tree retains the default ie sees everything
	if "Sales Manager" in roles and not in_tree:
		return ""

	owner_field = _OWNER_FIELD[doctype]
	DT = frappe.qb.DocType(doctype)
	Todo = frappe.qb.DocType("ToDo").as_("_todo")

	if in_tree:
		# Owner is the user themselves or any member of their subtree
		q1 = (DT[owner_field] == user) | DT[owner_field].isin(_team_mem_query(user))
		# Assigned to the user or any member of their subtree by ToDo
		q2 = DT.name.isin(
			frappe.qb.from_(Todo)
			.select(Todo.reference_name)
			.where(
				(Todo.reference_type == doctype)
				& (Todo.status != "Cancelled")
				& ((Todo.allocated_to == user) | (Todo.allocated_to.isin(_team_mem_query(user))))
			)
		)
		return q1 | q2

	# Sales User default: own records and records directly assigned to them
	q1 = DT[owner_field] == user
	q2 = DT.name.isin(
		frappe.qb.from_(Todo)
		.select(Todo.reference_name)
		.where((Todo.reference_type == doctype) & (Todo.status != "Cancelled") & (Todo.allocated_to == user))
	)
	return q1 | q2


def _condition_sql(cond) -> str:
	"""The condition as SQL, in brackets.

	Frappe joins every app's condition for a doctype with a bare " and ". Ours
	is an OR ("owner is me or assigned to me"); unbracketed, the next app's
	condition would bind to its second half only: "A or (B and theirs)".
	"""
	if not cond:
		return ""
	return "({})".format(cond.get_sql(with_namespace=True, quote_char="`", secondary_quote_char="'"))


def get_lead_permission_query_conditions(user=None):
	return _condition_sql(_permission_query_conditions(user, "CRM Lead"))


def get_deal_permission_query_conditions(user=None):
	return _condition_sql(_permission_query_conditions(user, "CRM Deal"))


def _has_permission(doc, ptype, user, doctype: str) -> bool | None:
	# True, not None: Frappe reads any falsy answer from a has_permission hook
	# as a denial, so standing aside means saying yes and leaving the decision
	# to the role permissions and the other apps' hooks.
	if org_hierarchy_skipped(doctype):
		return True

	if not user:
		user = frappe.session.user

	if user == "Administrator":
		return True

	roles = frappe.get_roles(user)
	if "System Manager" in roles:
		return True

	if ptype == "create" or not doc.name:
		return True

	in_tree = hierarchy_enabled() and _in_hierarchy(user)
	if "Sales Manager" in roles and not in_tree:
		return True

	conditions = _permission_query_conditions(user, doctype)
	DT = frappe.qb.DocType(doctype)
	return bool(
		frappe.qb.from_(DT).select(DT.name).where(DT.name == doc.name).where(conditions).limit(1).run()
	)


def has_lead_permission(doc, ptype, user):
	return _has_permission(doc, ptype, user, "CRM Lead")


def has_deal_permission(doc, ptype, user):
	return _has_permission(doc, ptype, user, "CRM Deal")


def _in_hierarchy(user: str) -> bool:
	return bool(frappe.db.exists("CRM Sales Hierarchy", {"user": user}))


def _team_mem_query(user: str):
	Mgr = frappe.qb.DocType("CRM Sales Hierarchy").as_("_sqmgr")
	Member = frappe.qb.DocType("CRM Sales Hierarchy").as_("_sqmem")
	return (
		frappe.qb.from_(Mgr)
		.join(Member)
		.on((Member.lft >= Mgr.lft) & (Member.lft <= Mgr.rgt))
		.select(Member.user)
		.where(Mgr.user == user)
	)
