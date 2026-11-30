const $=id=>document.getElementById(id);
let indexData=null,selectedCamera=null;

function formatTime(value){
  return new Date(value).toLocaleString([], {dateStyle:'medium',timeStyle:'short'});
}

function selectedSnapshots(){
  return indexData?.cameras.find(camera=>camera.id===selectedCamera)?.snapshots||[];
}

function showSelected(){
  const camera=indexData?.cameras.find(item=>item.id===selectedCamera);
  const snapshots=selectedSnapshots();
  const image=$('snapshot');
  if(!camera||!snapshots.length){
    image.hidden=true;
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

function showCameras(){
  const select=$('camera');
  const previous=selectedCamera;
  select.replaceChildren();
  for(const camera of indexData.cameras){
    const option=document.createElement('option');
    option.value=camera.id;
    option.textContent=`${camera.name}${camera.model&&camera.model!==camera.name?' — '+camera.model:''} (${camera.count})`;
    select.append(option);
  }
  selectedCamera=indexData.cameras.some(camera=>camera.id===previous)?previous:(indexData.cameras[0]?.id||null);
  select.value=selectedCamera||'';
  const snapshots=selectedSnapshots();
  $('timeline').min=0;
  $('timeline').max=Math.max(0,snapshots.length-1);
  $('timeline').value=Math.max(0,snapshots.length-1);
  showSelected();
}

async function refresh(){
  $('updated').textContent='Refreshing…';
  try{
    const response=await fetch(`index.json?v=${Date.now()}`,{cache:'no-store'});
    if(!response.ok)throw new Error(`Snapshot index request failed (${response.status})`);
    indexData=await response.json();
    $('updated').textContent=`Updated ${formatTime(indexData.generated_at)} · last ${indexData.retention_hours} hours`;
    showCameras();
  }catch(error){
    $('updated').textContent=error.message;
    if(!indexData){$('message').textContent='No snapshot index is available yet.';$('message').hidden=false;}
  }
}

$('refresh').addEventListener('click',refresh);
$('camera').addEventListener('change',()=>{
  selectedCamera=$('camera').value;
  const snapshots=selectedSnapshots();
  $('timeline').value=Math.max(0,snapshots.length-1);
  showSelected();
});
$('timeline').addEventListener('input',showSelected);
$('openImage').addEventListener('click',()=>{
  const shot=selectedSnapshots()[+$('timeline').value];
  if(shot)window.open(shot.url,'_blank','noopener');
});
refresh();
setInterval(refresh,60000);
