frappe.pages["erp-migration"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("ERP Migration"),
		single_column: true,
	});

	// the studio owns the full viewport under the page head
	$(wrapper).find(".layout-main-section-wrapper").addClass("emig-host");
	$(wrapper).find(".page-head").addClass("emig-page-head");

	frappe
		.require(["erp_migration.bundle.js", "erp_migration.bundle.css"])
		.then(() => {
			wrapper.studio = new erp_migrate.Studio(
				$(wrapper).find(".layout-main-section").get(0),
				page
			);
		})
		.catch((e) => {
			frappe.msgprint({
				title: __("Could not load the migration studio"),
				message: __("Run <code>bench build --app erp_migrate</code> and reload.") + `<br><pre>${e}</pre>`,
				indicator: "red",
			});
		});
};

frappe.pages["erp-migration"].on_page_show = function (wrapper) {
	wrapper.studio?.canvas?.fit();
};
