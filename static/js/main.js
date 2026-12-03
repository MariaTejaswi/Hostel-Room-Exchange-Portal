/**
 * RoomLoop Main Interactive Script
 * Lightweight vanilla JS / Alpine.js handlers for drawer, dropdowns, modals, toasts.
 */

document.addEventListener("DOMContentLoaded", function () {
  // 1. Mobile Sidebar Drawer Toggle
  const sidebar = document.getElementById("app-sidebar");
  const sidebarToggle = document.getElementById("mobile-sidebar-toggle");
  const sidebarBackdrop = document.getElementById("sidebar-backdrop");

  function openSidebar() {
    if (sidebar) sidebar.classList.add("mobile-open");
    if (sidebar) sidebar.style.transform = "translateX(0)";
    if (sidebarBackdrop) sidebarBackdrop.classList.remove("hidden");
    if (sidebarToggle) sidebarToggle.setAttribute("aria-expanded", "true");
    document.body.classList.add("sidebar-drawer-open");
    if (sidebar) {
      const firstLink = sidebar.querySelector("a");
      if (firstLink) firstLink.focus();
    }
  }

  function closeSidebar() {
    if (sidebar) sidebar.classList.remove("mobile-open");
    if (sidebar) {
      sidebar.style.transform = window.innerWidth < 1024 ? "translateX(-100%)" : "translateX(0)";
    }
    if (sidebarBackdrop) sidebarBackdrop.classList.add("hidden");
    if (sidebarToggle) sidebarToggle.setAttribute("aria-expanded", "false");
    document.body.classList.remove("sidebar-drawer-open");
  }

  if (sidebarToggle) {
    sidebarToggle.addEventListener("click", function (e) {
      e.stopPropagation();
      if (sidebar && sidebar.classList.contains("mobile-open")) closeSidebar();
      else openSidebar();
    });
  }

  if (sidebarBackdrop) {
    sidebarBackdrop.addEventListener("click", closeSidebar);
  }

  // 2. User Profile Dropdown
  const userMenuBtn = document.getElementById("user-menu-button");
  const userMenuDropdown = document.getElementById("user-menu-dropdown");
  const notifBellBtn = document.getElementById("notification-bell-btn");
  const notifDropdown = document.getElementById("notification-dropdown");

  if (userMenuBtn && userMenuDropdown) {
    userMenuBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      if (notifDropdown) notifDropdown.classList.add("hidden");
      userMenuDropdown.classList.toggle("hidden");
    });
  }

  // 2b. Notification Bell Dropdown
  if (notifBellBtn && notifDropdown) {
    notifBellBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      if (userMenuDropdown) userMenuDropdown.classList.add("hidden");
      notifDropdown.classList.toggle("hidden");
      const isExpanded = !notifDropdown.classList.contains("hidden");
      notifBellBtn.setAttribute("aria-expanded", isExpanded ? "true" : "false");
    });
  }

  // Close open topbar dropdowns on outside click or ESC key
  document.addEventListener("click", function (e) {
    if (userMenuDropdown && !userMenuDropdown.contains(e.target) && userMenuBtn && !userMenuBtn.contains(e.target)) {
      userMenuDropdown.classList.add("hidden");
    }
    if (notifDropdown && !notifDropdown.contains(e.target) && notifBellBtn && !notifBellBtn.contains(e.target)) {
      notifDropdown.classList.add("hidden");
      if (notifBellBtn) notifBellBtn.setAttribute("aria-expanded", "false");
    }
  });

  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") {
      if (sidebar && sidebar.classList.contains("mobile-open")) {
        closeSidebar();
        if (sidebarToggle) sidebarToggle.focus();
      }
      if (userMenuDropdown) userMenuDropdown.classList.add("hidden");
      if (notifDropdown) {
        notifDropdown.classList.add("hidden");
        if (notifBellBtn) notifBellBtn.setAttribute("aria-expanded", "false");
      }
    }
  });

  window.addEventListener("resize", function () {
    closeSidebar();
  });

  if (sidebar) {
    sidebar.querySelectorAll("a").forEach((link) => {
      link.addEventListener("click", function () {
        if (window.innerWidth < 1024) closeSidebar();
      });
    });
  }

  // 3. Password visibility toggle
  const togglePasswordBtns = document.querySelectorAll("[data-toggle-password]");
  togglePasswordBtns.forEach((btn) => {
    btn.addEventListener("click", function () {
      const targetId = this.getAttribute("data-toggle-password");
      const targetInput = document.getElementById(targetId);
      if (targetInput) {
        if (targetInput.type === "password") {
          targetInput.type = "text";
          this.setAttribute("aria-label", "Hide password");
        } else {
          targetInput.type = "password";
          this.setAttribute("aria-label", "Show password");
        }
      }
    });
  });

  // 4. Auto-dismiss Toast Messages
  const toastElements = document.querySelectorAll("[data-toast]");
  toastElements.forEach((toast) => {
    setTimeout(() => {
      toast.style.transition = "opacity 0.3s ease, transform 0.3s ease";
      toast.style.opacity = "0";
      toast.style.transform = "translateY(-10px)";
      setTimeout(() => toast.remove(), 300);
    }, 5000);

    const closeBtn = toast.querySelector("[data-close-toast]");
    if (closeBtn) {
      closeBtn.addEventListener("click", () => {
        toast.remove();
      });
    }
  });

  // 5. Real-time Client Table Search Filter
  const tableSearchInputs = document.querySelectorAll("[data-table-filter]");
  tableSearchInputs.forEach((input) => {
    input.addEventListener("input", function () {
      const targetTableId = this.getAttribute("data-table-filter");
      const query = this.value.toLowerCase().trim();
      const table = document.getElementById(targetTableId);
      if (!table) return;

      const rows = table.querySelectorAll("tbody tr");
      rows.forEach((row) => {
        const text = row.textContent.toLowerCase();
        if (text.includes(query)) {
          row.style.display = "";
        } else {
          row.style.display = "none";
        }
      });
    });
  });

  // 7. Interactive Category Filter for Cards Grid
  const cardFilterBtns = document.querySelectorAll("[data-card-filter]");
  cardFilterBtns.forEach((btn) => {
    btn.addEventListener("click", function () {
      const targetGridId = this.getAttribute("data-target-grid");
      const category = this.getAttribute("data-card-filter");
      const grid = document.getElementById(targetGridId);
      if (!grid) return;

      // Update button active state
      const siblingBtns = this.parentElement.querySelectorAll("[data-card-filter]");
      siblingBtns.forEach((b) => {
        b.classList.remove("bg-[#702C3B]", "bg-teal-700", "text-white", "shadow-sm");
        b.classList.add("bg-white", "text-slate-600", "hover:bg-slate-50");
      });
      this.classList.remove("bg-white", "text-slate-600", "hover:bg-slate-50");
      this.classList.add("bg-[#702C3B]", "text-white", "shadow-sm");

      // Filter cards
      const cards = grid.querySelectorAll("[data-category]");
      cards.forEach((card) => {
        const cardCat = card.getAttribute("data-category");
        if (category === "all" || cardCat === category) {
          card.style.display = "";
        } else {
          card.style.display = "none";
        }
      });
    });
  });

  // 8. Live Dashboard Statistics Refresh Handler (Fail-safe, abort-safe)
  let isRefreshingStats = false;
  let statsAbortController = null;
  const refreshStatsButtons = document.querySelectorAll("#btn-refresh-dashboard-stats, .btn-refresh-stats");

  window.addEventListener("pagehide", function () {
    if (statsAbortController) {
      statsAbortController.abort();
      statsAbortController = null;
    }
  });

  async function performStatsRefresh(btn) {
    if (isRefreshingStats) return;
    isRefreshingStats = true;
    if (statsAbortController) {
      statsAbortController.abort();
    }
    statsAbortController = new AbortController();

    const icon = btn.querySelector("svg") || document.getElementById("refresh-stats-icon");
    if (icon) icon.classList.add("animate-spin", "text-[#702C3B]");
    btn.setAttribute("aria-busy", "true");
    btn.disabled = true;

    try {
      const response = await fetch("/dashboard/api/stats/", {
        method: "GET",
        signal: statsAbortController.signal,
        headers: {
          "X-Requested-With": "XMLHttpRequest",
          "Accept": "application/json",
        },
      });

      if (!response.ok) {
        throw new Error(`HTTP error ${response.status}`);
      }

      const data = await response.json();
      if (data && data.status === "success" && data.stats) {
        // Update all DOM elements with matching data-stat attribute
        for (const [key, value] of Object.entries(data.stats)) {
          const elements = document.querySelectorAll(`[data-stat="${key}"]`);
          elements.forEach((el) => {
            el.textContent = value;
            el.classList.add("transition-colors", "duration-300", "text-[#702C3B]");
            setTimeout(() => {
              el.classList.remove("text-[#702C3B]");
            }, 1000);
          });
        }

        // Update occupancy chart bars if present
        const totalBeds = Number(data.stats.total_beds || 0);
        const occupiedBeds = Number(data.stats.occupied_beds || 0);
        const vacantBeds = Number(data.stats.vacant_beds || 0);
        const occBar = document.querySelector('[data-bar="occupied"]');
        const vacBar = document.querySelector('[data-bar="vacant"]');
        if (occBar) {
          const occH = totalBeds > 0 && occupiedBeds > 0 ? Math.max(8, Math.min(100, Math.round((occupiedBeds / totalBeds) * 100))) : 0;
          occBar.style.height = `${occH}%`;
          occBar.style.minHeight = occH === 0 ? "2px" : "";
        }
        if (vacBar) {
          const vacH = totalBeds > 0 && vacantBeds > 0 ? Math.max(8, Math.min(100, Math.round((vacantBeds / totalBeds) * 100))) : 0;
          vacBar.style.height = `${vacH}%`;
          vacBar.style.minHeight = vacH === 0 ? "2px" : "";
        }

        // Update timestamp if present
        const timestampEls = document.querySelectorAll("[data-stat-timestamp]");
        timestampEls.forEach((el) => {
          el.textContent = "Updated just now";
        });
      }
    } catch (err) {
      if (!err || err.name !== "AbortError") {
        console.warn("Dashboard statistics refresh failed:", err);
      }
    } finally {
      if (icon) icon.classList.remove("animate-spin", "text-[#702C3B]");
      btn.removeAttribute("aria-busy");
      btn.disabled = false;
      isRefreshingStats = false;
    }
  }

  refreshStatsButtons.forEach((btn) => {
    btn.addEventListener("click", function (e) {
      e.preventDefault();
      performStatsRefresh(this);
    });
  });
});
