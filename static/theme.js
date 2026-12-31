// Loaded in <head> so the saved theme applies before first paint.
if (localStorage.getItem("theme") === "dark") document.documentElement.classList.add("dark");

function toggleTheme() {
  const isDark = document.documentElement.classList.toggle("dark");
  localStorage.setItem("theme", isDark ? "dark" : "light");
}
