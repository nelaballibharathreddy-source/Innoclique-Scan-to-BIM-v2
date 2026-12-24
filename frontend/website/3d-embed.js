/* Innoclique: the 3D model generator shown in this page (section #model3d, served from 3d/?embed=1).
   The generator reports its height so the section always fits it, and asks this page to scroll to a point of it. */
(function () {
  var frame = document.getElementById('model3dFrame');
  if (!frame) return;
  window.addEventListener('message', function (event) {
    if (event.source !== frame.contentWindow || event.origin !== window.location.origin || !event.data) return;
    if (event.data.type === 'innoclique-3d-height') {
      frame.style.height = Math.max(600, Math.ceil(event.data.height)) + 'px';
    } else if (event.data.type === 'innoclique-3d-scroll') {
      var top = frame.getBoundingClientRect().top + window.scrollY + (event.data.top || 0) - 84;
      window.scrollTo({ top: top, behavior: 'smooth' });
    }
  });
})();
