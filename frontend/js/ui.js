// ── UI Helpers ─────────────────────────────────────────────────────────────────

let filesLoadedOnce = false;
let emailInitedOnce = false;
let calendarInitedOnce = false;
let skillsInitedOnce = false;
let lessonsInitedOnce = false;
let routinesInitedOnce = false;

function scrollTabs(direction) {
  document.getElementById('tabs-scroller').scrollBy({ left: direction * 160, behavior: 'smooth' });
}

// The arrows only make sense when the tab strip actually overflows its
// container, and each side should disable itself once you've scrolled all
// the way there — otherwise they sit at the edge doing nothing and look
// broken/invisible rather than genuinely reflecting whether scrolling is
// possible. Re-run on resize (window growing/shrinking changes whether the
// strip overflows at all) and on scroll (reaching either end).
function updateTabArrows() {
  const scroller = document.getElementById('tabs-scroller');
  const arrows = document.querySelectorAll('.tabs-arrow');
  const leftArrow = arrows[0], rightArrow = arrows[1];
  if (!scroller || !leftArrow || !rightArrow) return;
  const overflowing = scroller.scrollWidth > scroller.clientWidth + 1;
  leftArrow.disabled = !overflowing || scroller.scrollLeft <= 0;
  rightArrow.disabled = !overflowing || scroller.scrollLeft >= scroller.scrollWidth - scroller.clientWidth - 1;
  leftArrow.style.opacity = leftArrow.disabled ? '0.25' : '1';
  rightArrow.style.opacity = rightArrow.disabled ? '0.25' : '1';
}
window.addEventListener('resize', updateTabArrows);
document.addEventListener('DOMContentLoaded', () => {
  updateTabArrows();
  const scroller = document.getElementById('tabs-scroller');
  if (scroller) scroller.addEventListener('scroll', updateTabArrows);
});

function switchTab(name) {
  // Tab consolidation: Agent mode has been merged into Chat (Chat runs the
  // exact same /api/agent tool loop), Calendar now lives inside Email (which
  // has always carried the calendar peek), and Projects was removed — legacy
  // callers (slash commands, older code paths) still send these names, so
  // normalize instead of erroring on a missing tab.
  if (name === 'agent' || name === 'codeprojects') name = 'chat';
  if (name === 'calendar') name = 'email';
  document.querySelectorAll('.tab').forEach(t => {
    t.classList.toggle('active', t.dataset.tab === name);
  });
  document.querySelectorAll('.tab-panel').forEach(p => {
    p.classList.toggle('active', p.id === 'tab-' + name);
  });
  if (name === 'files' && !filesLoadedOnce) { filesLoadedOnce = true; exInit(); exLoadRoots(); loadFileList(''); }
  if (name === 'email' && !emailInitedOnce) { emailInitedOnce = true; initEmailTab(); }
  // The full Calendar UI (feed URL, accounts, pending events) now lives in the
  // Email tab, so the first Email visit initializes it too.
  if (name === 'email' && !calendarInitedOnce) { calendarInitedOnce = true; initCalendarTab(); }
  if (name === 'skills' && !skillsInitedOnce) { skillsInitedOnce = true; loadSkills(); }
  if (name === 'lessons' && !lessonsInitedOnce) { lessonsInitedOnce = true; loadLessons(); }
  if (name === 'routines' && !routinesInitedOnce) { routinesInitedOnce = true; loadRoutines(); }
  if (name === 'search' && !searchIndexCheckedOnce) { searchIndexCheckedOnce = true; checkSearchIndexStatus(); }
  // Reflect whatever agent-mode state the current conversation implies (an
  // agent task opened from the sidebar shows the ⚡ tier control).
  applyAgentModeUI();
}
