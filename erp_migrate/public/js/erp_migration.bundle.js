// Entry point loaded by the ERP Migration desk page via frappe.require().
import { guideHtml } from "./erp_migration/guides";
import { Studio } from "./erp_migration/studio";

frappe.provide("erp_migrate");
erp_migrate.Studio = Studio;
// the Migration Source form reuses the same guidance, so expose it
erp_migrate.guideHtml = guideHtml;

export { Studio, guideHtml };
