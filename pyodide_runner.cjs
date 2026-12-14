const {loadPyodide}=require("pyodide");
const readline=require("node:readline");
(async()=>{
  let output="";
  const py=await loadPyodide({stdout: line=>{output+=line+"\n";}, stderr:()=>{}});
  const lines=readline.createInterface({input:process.stdin});
  for await(const line of lines){
    output="";
    try{
      const value=py.runPython(JSON.parse(line));
      value?.destroy?.();
      process.stdout.write(JSON.stringify([true,output])+"\n");
    }catch(e){
      process.stdout.write(JSON.stringify([false,String(e).slice(-250)])+"\n");
    }
  }
})().catch(e=>{console.error(String(e));process.exitCode=1});
