const $=id=>document.getElementById(id);
const THUMBNAILS_VISIBLE=5;
let indexData=null,selectedCamera=null,thumbnailStart=0;

function formatTime(value){
  return new Date(value).toLocaleString([], {dateStyle:'medium',timeStyle:'short'});
}

function cameraFor(id=selectedCamera){
  return indexData?.cameras.find(camera=>camera.id===id)||null;
}

function selectedSnapshots(){
  return cameraFor()?.snapshots||[];
}

function currentView(){
  const snapshots=selectedSnapshots();
  const i=snapshots.length?Math.max(0,Math.min(snapshots.length-1,+$('timeline').value)):0;
  return {cameraId:selectedCamera,shot:snapshots[i]||null,wasLatest:!snapshots.length||i===snapshots.length-1};
}

function setCamera(id){
  selectedCamera=id;
  $('camera').value=id||'';
  const snapshots=selectedSnapshots();
  $('timeline').min=0;
  $('timeline').max=Math.max(0,snapshots.length-1);
  $('timeline').value=Math.max(0,snapshots.length-1);
  keepSelectedThumbnailVisible();
  showSelected();
  showThumbnails();
}

function showSelected(){
  const camera=cameraFor();
  const snapshots=selectedSnapshots();
  const image=$('snapshot');
  if(!camera||!snapshots.length){
    image.hidden=true;
    image.removeAttribute('src');
    $('openImage').hidden=true;
    $('timeline').max=0;
    $('position').textContent='';
    $('time').textContent='';
    $('message').textContent='No snapshots received yet.';
    $('message').hidden=false;
    return;
  }
  const slider=$('timeline');
  const i=Math.max(0,Math.min(snapshots.length-1,+slider.value));
  const shot=snapshots[i];
  slider.max=snapshots.length-1;
  slider.value=i;
  image.src=shot.url;
  image.hidden=false;
  $('message').hidden=true;
  $('openImage').hidden=false;
  $('time').textContent=formatTime(shot.captured_at);
  $('position').textContent=`${i+1} of ${snapshots.length} · ${camera.name}${camera.model&&camera.model!==camera.name?' · '+camera.model:''}`;
}

function keepSelectedThumbnailVisible(){
  const cameras=indexData?.cameras||[];
  const selectedIndex=cameras.findIndex(camera=>camera.id===selectedCamera);
  if(selectedIndex<0)return;
  if(selectedIndex<thumbnailStart)thumbnailStart=selectedIndex;
  else if(selectedIndex>=thumbnailStart+THUMBNAILS_VISIBLE)thumbnailStart=selectedIndex-THUMBNAILS_VISIBLE+1;
}

function showThumbnails(){
  const cameras=indexData?.cameras||[];
  const list=$('thumbnailList');
  const strip=$('cameraStrip');
  const maxStart=Math.max(0,cameras.length-THUMBNAILS_VISIBLE);
  thumbnailStart=Math.max(0,Math.min(maxStart,thumbnailStart));
  list.replaceChildren();
  list.dataset.count=String(Math.min(THUMBNAILS_VISIBLE,cameras.length));
  strip.hidden=cameras.length===0;
  for(const camera of cameras.slice(thumbnailStart,thumbnailStart+THUMBNAILS_VISIBLE)){
    const latest=camera.snapshots?.[camera.snapshots.length-1];
    if(!latest)continue;
    const button=document.createElement('button');
    button.type='button';
    button.className='camera-thumbnail';
    button.setAttribute('role','listitem');
    button.setAttribute('aria-label',`Show latest image from ${camera.name}`);
    button.setAttribute('aria-pressed',String(camera.id===selectedCamera));
    const image=document.createElement('img');
    image.src=latest.url;
    image.alt='';
    image.loading='lazy';
    const caption=document.createElement('span');
    caption.className='thumbnail-caption';
    caption.textContent=camera.name+(camera.model&&camera.model!==camera.name?` · ${camera.model}`:'');
    button.append(image,caption);
    button.addEventListener('click',()=>setCamera(camera.id));
    list.append(button);
  }
  $('thumbPrev').disabled=thumbnailStart===0;
  $('thumbNext').disabled=thumbnailStart>=maxStart;
}

function showCameras(view=null){
  const select=$('camera');
  select.replaceChildren();
  for(const camera of indexData.cameras){
    const option=document.createElement('option');
    option.value=camera.id;
    option.textContent=`${camera.name}${camera.model&&camera.model!==camera.name?' — '+camera.model:''} (${camera.count})`;
    select.append(option);
  }
  selectedCamera=indexData.cameras.some(camera=>camera.id===selectedCamera)?selectedCamera:(indexData.cameras[0]?.id||null);
  select.value=selectedCamera||'';
  const snapshots=selectedSnapshots();
  let targetIndex=Math.max(0,snapshots.length-1);
  if(view&&view.cameraId===selectedCamera&&!view.wasLatest&&snapshots.length){
    const exactIndex=snapshots.findIndex(shot=>shot.url===view.shot?.url);
    if(exactIndex>=0){
      targetIndex=exactIndex;
    }else if(view.shot?.captured_at){
      const previousTime=Date.parse(view.shot.captured_at);
      targetIndex=snapshots.reduce((best,shot,index)=>Math.abs(Date.parse(shot.captured_at)-previousTime)<Math.abs(Date.parse(snapshots[best].captured_at)-previousTime)?index:best,0);
    }
  }
  $('timeline').min=0;
  $('timeline').max=Math.max(0,snapshots.length-1);
  $('timeline').value=targetIndex;
  keepSelectedThumbnailVisible();
  showSelected();
  showThumbnails();
}

async function refresh(){
  $('updated').textContent='Refreshing…';
  try{
    const response=await fetch(`index.json?v=${Date.now()}`,{cache:'no-store'});
    if(!response.ok)throw new Error(`Snapshot index request failed (${response.status})`);
    const nextIndex=await response.json();
    const view=currentView();
    indexData=nextIndex;
    $('updated').textContent=`Updated ${formatTime(indexData.generated_at)} · last ${indexData.retention_hours} hours`;
    showCameras(view);
  }catch(error){
    $('updated').textContent=error.message;
    if(!indexData){$('message').textContent='No snapshot index is available yet.';$('message').hidden=false;}
  }
}

function moveThumbnailWindow(direction){
  const maxStart=Math.max(0,(indexData?.cameras.length||0)-THUMBNAILS_VISIBLE);
  thumbnailStart=Math.max(0,Math.min(maxStart,thumbnailStart+direction));
  showThumbnails();
}

$('refresh').addEventListener('click',refresh);
$('camera').addEventListener('change',()=>setCamera($('camera').value));
const timeline=$('timeline');
timeline.addEventListener('input',showSelected);
// Some browsers emit the final range value as `change` after keyboard input.
// Redraw there as well so the selected frame cannot be left behind the slider.
timeline.addEventListener('change',showSelected);
timeline.addEventListener('keyup',event=>{
  if(['ArrowLeft','ArrowRight','ArrowUp','ArrowDown','PageUp','PageDown','Home','End'].includes(event.key))showSelected();
});
$('thumbPrev').addEventListener('click',()=>moveThumbnailWindow(-1));
$('thumbNext').addEventListener('click',()=>moveThumbnailWindow(1));
$('openImage').addEventListener('click',()=>{
  const shot=selectedSnapshots()[+$('timeline').value];
  if(shot)window.open(shot.url,'_blank','noopener');
});
refresh();
setInterval(refresh,60000);
