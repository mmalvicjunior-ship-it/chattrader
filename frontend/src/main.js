import { initDashboard } from "./pages/dashboard.js";
import { initConnections } from "./pages/connections.js";

function initApp() {
  initDashboard();
  initConnections();
}

document.addEventListener("DOMContentLoaded", initApp);
