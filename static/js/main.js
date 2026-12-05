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

  // 2. User Profile & Universal Notifications Dropdown (Live Polling + AJAX Actions)
  const userMenuBtn = document.getElementById("user-menu-button");
  const userMenuDropdown = document.getElementById("user-menu-dropdown");
  const notifContainer = document.getElementById("notification-bell-container");
  const notifBellBtn = document.getElementById("notification-bell-btn");
  const notifDropdown = document.getElementById("notification-dropdown");
  const notifBadge = document.getElementById("notification-bell-badge");
  const notifHeaderCounts = document.getElementById("notification-header-counts");
  const notifMarkAllForm = document.getElementById("notification-mark-all-form");
  const notifListContainer = document.getElementById("notification-dropdown-list");
  const notifLoadingState = document.getElementById("notification-loading-state");
  const notifErrorState = document.getElementById("notification-error-state");

  function getCsrfToken() {
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    if (match) return decodeURIComponent(match[1]);
    const input = document.querySelector("input[name='csrfmiddlewaretoken']");
    return input ? input.value : "";
  }

  function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text == null ? "" : String(text);
    return div.innerHTML;
  }

  function getNotificationIcon(type) {
    if (type === "transfer_completed") return "✓";
    if (type === "acceptance_required" || type === "proposal_created") return "⇄";
    if (type === "approval_updated") return "🛡️";
    return "🔔";
  }

  function updateNotificationCountUI(unreadCount) {
    const count = Math.max(0, Number(unreadCount) || 0);
    if (notifBellBtn) {
      notifBellBtn.setAttribute("aria-label", `Notifications (${count} unread)`);
    }
    if (notifBadge) {
      if (count > 0) {
        notifBadge.textContent = count > 9 ? "9+" : String(count);
        notifBadge.classList.remove("hidden");
      } else {
        notifBadge.textContent = "0";
        notifBadge.classList.add("hidden");
      }
    }
    const sidebarBadges = document.querySelectorAll("[data-notification-sidebar-badge]");
    sidebarBadges.forEach((badge) => {
      if (count > 0) {
        badge.textContent = count > 99 ? "99+" : String(count);
        badge.classList.remove("hidden");
      } else {
        badge.textContent = "0";
        badge.classList.add("hidden");
      }
    });
    if (notifHeaderCounts) {
      let pill = document.getElementById("notification-unread-pill");
      if (count > 0) {
        if (!pill) {
          pill = document.createElement("span");
          pill.id = "notification-unread-pill";
          pill.className = "px-2 py-0.5 rounded-full text-[10px] font-bold bg-[#702C3B] text-white";
          notifHeaderCounts.appendChild(pill);
        }
        pill.textContent = `${count} new`;
      } else if (pill) {
        pill.remove();
      }
    }
    if (notifMarkAllForm) {
      if (count > 0) notifMarkAllForm.classList.remove("hidden");
      else notifMarkAllForm.classList.add("hidden");
    }
  }

  function renderDropdownNotifications(items) {
    if (!notifListContainer) return;
    if (!Array.isArray(items) || items.length === 0) {
      notifListContainer.innerHTML = `
        <div class="py-8 px-4 text-center">
          <svg class="w-8 h-8 text-[#8A7B72]/50 mx-auto mb-2" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.6" d="M15 17h5l-1.405-1.405A2.032 2.032 0 0118 14.158V11a6.002 6.002 0 00-4-5.659V5a2 2 0 10-4 0v.341C7.67 6.165 6 8.388 6 11v3.159c0 .538-.214 1.055-.595 1.436L4 17h5m6 0v1a3 3 0 11-6 0v-1m6 0H9"/>
          </svg>
          <p class="text-xs font-semibold text-[#49372F]">No notifications yet</p>
          <p class="text-[11px] text-[#8A7B72] mt-0.5">You're all caught up with your updates.</p>
        </div>
      `;
      return;
    }

    notifListContainer.innerHTML = items.slice(0, 5).map((item) => {
      const unreadDot = item.is_read
        ? ""
        : `<span class="w-2 h-2 rounded-full bg-[#702C3B] shrink-0" title="Unread"></span>`;
      const bgClass = item.is_read ? "" : "bg-[#FAF4EB]/35";
      const iconBoxClass = item.is_read
        ? "bg-[#FAF4EB] text-[#702C3B] border border-[#E8DED4]"
        : "bg-[#702C3B] text-white";
      const href = escapeHtml(item.open_url || item.target_url || "/exchange/notifications/");
      const openLabel = item.target_url ? ` &bull; <span class="font-bold text-[#702C3B]">Open &rarr;</span>` : "";
      return `
        <a href="${href}" data-notif-id="${escapeHtml(item.id)}" class="notification-dropdown-item block p-3.5 hover:bg-[#FAF4EB]/60 transition-colors flex items-start gap-3 ${bgClass} text-left no-underline">
          <div class="w-8 h-8 rounded-lg ${iconBoxClass} flex items-center justify-center shrink-0 text-xs font-bold mt-0.5">
            ${getNotificationIcon(item.notification_type)}
          </div>
          <div class="min-w-0 flex-1">
            <div class="flex items-center justify-between gap-1">
              <span class="text-[11px] font-bold text-[#35251F] truncate block">${escapeHtml(item.title || item.notification_type_display)}</span>
              ${unreadDot}
            </div>
            <p class="text-xs text-[#49372F] mt-0.5 line-clamp-2 leading-relaxed">${escapeHtml(item.message)}</p>
            <span class="text-[10px] text-[#8A7B72] mt-1 block">${escapeHtml(item.created_at_display)}${openLabel}</span>
          </div>
        </a>
      `;
    }).join("");
  }

  let notifAbortController = null;
  let isFetchingNotifs = false;

  async function refreshNotifications(showLoader = false) {
    if (!notifContainer || isFetchingNotifs) return;
    const apiUrl = notifContainer.getAttribute("data-notifications-api");
    if (!apiUrl) return;

    isFetchingNotifs = true;
    if (notifAbortController) notifAbortController.abort();
    notifAbortController = new AbortController();

    if (showLoader && notifLoadingState) notifLoadingState.classList.remove("hidden");
    if (notifErrorState) notifErrorState.classList.add("hidden");

    try {
      const resp = await fetch(`${apiUrl}?limit=5`, {
        method: "GET",
        signal: notifAbortController.signal,
        headers: {
          "X-Requested-With": "XMLHttpRequest",
          "Accept": "application/json",
        },
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      if (data && data.status === "ok") {
        updateNotificationCountUI(data.unread_count);
        renderDropdownNotifications(data.notifications);
      }
    } catch (err) {
      if (!err || err.name !== "AbortError") {
        if (notifErrorState && notifDropdown && !notifDropdown.classList.contains("hidden")) {
          notifErrorState.classList.remove("hidden");
        }
      }
    } finally {
      if (notifLoadingState) notifLoadingState.classList.add("hidden");
      isFetchingNotifs = false;
    }
  }

  if (notifMarkAllForm) {
    notifMarkAllForm.addEventListener("submit", async function (e) {
      const markReadUrl = notifContainer ? notifContainer.getAttribute("data-mark-read-url") : null;
      if (!markReadUrl) return;
      e.preventDefault();
      try {
        const resp = await fetch(markReadUrl, {
          method: "POST",
          headers: {
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json",
            "X-CSRFToken": getCsrfToken(),
          },
        });
        if (resp.ok) {
          const data = await resp.json();
          updateNotificationCountUI(data.unread_count || 0);
          await refreshNotifications(false);
        }
      } catch (err) {
        console.warn("AJAX mark-all-read failed:", err);
      }
    });
  }

  if (notifContainer) {
    const pollIntervalMs = 25000;
    const pollTimer = setInterval(function () {
      if (!document.hidden) refreshNotifications(false);
    }, pollIntervalMs);

    window.addEventListener("pagehide", function () {
      clearInterval(pollTimer);
      if (notifAbortController) {
        notifAbortController.abort();
        notifAbortController = null;
      }
    });
  }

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
      if (isExpanded) {
        refreshNotifications(true);
      }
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
