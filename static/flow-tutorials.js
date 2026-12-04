const tutorialVideo = document.getElementById('flow-lesson-video');
if (tutorialVideo && window.matchMedia('(max-width: 640px) and (orientation: portrait)').matches) {
  tutorialVideo.dataset.orientation = 'vertical';
  tutorialVideo.poster = tutorialVideo.dataset.verticalPoster;
  tutorialVideo.src = tutorialVideo.dataset.verticalSrc;
}
