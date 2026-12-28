using System;
using System.Runtime.InteropServices;
public static class FitSample {
    [StructLayout(LayoutKind.Sequential)]
    public struct Mem { public UInt32 version; public UInt64 total, reserved, free, used; }
    [StructLayout(LayoutKind.Sequential)]
    public struct Ram { public UInt32 length, load; public UInt64 total, free, totalPage, freePage, totalVirtual, freeVirtual, extendedFree; }
    const string Nv = @"C:\Windows\System32\nvml.dll";
    [DllImport(Nv, CallingConvention=CallingConvention.Cdecl)] static extern int nvmlInit_v2();
    [DllImport(Nv, CallingConvention=CallingConvention.Cdecl)] static extern int nvmlDeviceGetHandleByUUID([MarshalAs(UnmanagedType.LPStr)] string uuid, out IntPtr device);
    [DllImport(Nv, CallingConvention=CallingConvention.Cdecl)] static extern int nvmlDeviceGetMemoryInfo_v2(IntPtr device, ref Mem mem);
    [DllImport(Nv, CallingConvention=CallingConvention.Cdecl)] static extern int nvmlDeviceGetTemperature(IntPtr device, UInt32 type, out UInt32 temp);
    [DllImport(Nv, CallingConvention=CallingConvention.Cdecl)] public static extern int nvmlShutdown();
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool GlobalMemoryStatusEx(ref Ram mem);
    static IntPtr dev;
    static void Check(int s) { if (s != 0) throw new Exception("NVML status "+s); }
    public static void Open(string uuid) { Check(nvmlInit_v2()); Check(nvmlDeviceGetHandleByUUID(uuid,out dev)); }
    public static UInt64[] Read() {
        Mem g=new Mem(); g.version=(UInt32)Marshal.SizeOf(typeof(Mem)) | (2u<<24);
        Ram r=new Ram(); r.length=(UInt32)Marshal.SizeOf(typeof(Ram));
        UInt32 t; Check(nvmlDeviceGetMemoryInfo_v2(dev,ref g)); Check(nvmlDeviceGetTemperature(dev,0,out t));
        if (!GlobalMemoryStatusEx(ref r) || r.free == 0 || g.total == 0 || g.free > g.total) throw new Exception("Invalid memory sample");
        return new UInt64[]{g.free,r.free,t,g.total,g.used,g.reserved};
    }
}
public static class PlacementProbe {
    [StructLayout(LayoutKind.Sequential)] public struct NvMem {public UInt32 version; public UInt64 total,reserved,free,used;}
    [StructLayout(LayoutKind.Sequential)] public struct Host {public UInt32 length,load; public UInt64 total,free,totalPage,freePage,totalVirtual,freeVirtual,extendedFree;}
    [StructLayout(LayoutKind.Sequential)] public struct CudaUuid {[MarshalAs(UnmanagedType.ByValArray, SizeConst=16)] public byte[] data;}
    const string Nv=@"C:\Windows\System32\nvml.dll";
    const string Cu=@"C:\Windows\System32\nvcuda.dll";
    [DllImport(Cu)] static extern int cuInit(UInt32 flags);
    [DllImport(Cu)] static extern int cuDeviceGet(out int device,int ordinal);
    [DllImport(Cu)] static extern int cuDeviceGetUuid(out CudaUuid uuid,int device);
    [DllImport(Cu)] static extern int cuCtxCreate_v2(out IntPtr ctx,UInt32 flags,int device);
    [DllImport(Cu)] static extern int cuCtxDestroy_v2(IntPtr ctx);
    [DllImport(Cu)] static extern int cuMemGetInfo_v2(out UIntPtr free,out UIntPtr total);
    [DllImport(Nv,CallingConvention=CallingConvention.Cdecl)] static extern int nvmlInit_v2();
    [DllImport(Nv,CallingConvention=CallingConvention.Cdecl)] static extern int nvmlDeviceGetHandleByUUID([MarshalAs(UnmanagedType.LPStr)] string uuid,out IntPtr device);
    [DllImport(Nv,CallingConvention=CallingConvention.Cdecl)] static extern int nvmlDeviceGetMemoryInfo_v2(IntPtr device, ref NvMem mem);
    [DllImport(Nv,CallingConvention=CallingConvention.Cdecl)] static extern int nvmlShutdown();
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool GlobalMemoryStatusEx(ref Host h);
    static void Ok(int code) {if(code!=0) throw new Exception("Device counter status "+code);}
    static UInt64 Board(IntPtr dev){NvMem m=new NvMem();m.version=(UInt32)Marshal.SizeOf(typeof(NvMem)) | (2u<<24);Ok(nvmlDeviceGetMemoryInfo_v2(dev,ref m));if (m.total==0 || m.free>m.total) throw new Exception("Invalid board observation");return m.free;}
    public static UInt64[] Measure(string expected){
        int dev; CudaUuid u; Ok(cuInit(0)); Ok(cuDeviceGet(out dev,0)); Ok(cuDeviceGetUuid(out u,dev));
        if (!String.Equals(expected.Replace("GPU-","").Replace("-",""),BitConverter.ToString(u.data).Replace("-",""),StringComparison.OrdinalIgnoreCase))throw new Exception("CUDA device differs from NVML pin");
        IntPtr ctx;Ok(cuCtxCreate_v2(out ctx,0,dev));try {Ok(nvmlInit_v2());try {IntPtr n;Ok(nvmlDeviceGetHandleByUUID(expected,out n));
        UInt64 before=Board(n);UIntPtr cf,ct;Ok(cuMemGetInfo_v2(out cf,out ct));UInt64 after=Board(n);Host h=new Host();h.length=(UInt32)Marshal.SizeOf(typeof(Host));if(!GlobalMemoryStatusEx(ref h)||h.free==0||cf.ToUInt64()>ct.ToUInt64()||ct.ToUInt64()==0)throw new Exception("Invalid memory counters");
        return new UInt64[]{cf.ToUInt64(),Math.Min(before,after),h.free,before,after};}finally{Ok(nvmlShutdown());}}finally{Ok(cuCtxDestroy_v2(ctx));}
    }
}
// Supervise only the owned server. Owner exit also terminates it if the host disconnects.
public sealed class OwnedPlacementProcess : IDisposable {
    IntPtr handle;
    public int Id {get;private set;}
    internal OwnedPlacementProcess(IntPtr handle,int pid){this.handle=handle;Id=pid;}
    [DllImport("kernel32",SetLastError=true)] static extern uint WaitForSingleObject(IntPtr handle,uint ms);
    [DllImport("kernel32",SetLastError=true)] static extern bool GetExitCodeProcess(IntPtr handle,out uint code);
    [DllImport("kernel32",SetLastError=true)] static extern bool TerminateProcess(IntPtr handle,uint code);
    [DllImport("kernel32")] static extern bool CloseHandle(IntPtr handle);
    public bool WaitForExit(int ms){uint r=WaitForSingleObject(handle,(uint)ms);if(r==0)return true;if(r==258)return false;throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());}
    public bool HasExited {get{return WaitForExit(0);}}
    public uint ExitCode {get{uint code;if(!HasExited||!GetExitCodeProcess(handle,out code))throw new InvalidOperationException("Process exit unavailable");return code;}}
    public void Kill(){if(!HasExited&&!TerminateProcess(handle,1)&&!HasExited)throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());}
    public void Dispose(){if(handle!=IntPtr.Zero){CloseHandle(handle);handle=IntPtr.Zero;}}
}
public static class PlacementLifetime {
    [StructLayout(LayoutKind.Sequential)] struct Limits {
        public long processTime,jobTime;
        public uint flags;
        public UIntPtr minWorking,maxWorking;
        public uint maxProcesses;
        public UIntPtr affinity;
        public uint priority,scheduling;
    }
    [StructLayout(LayoutKind.Sequential)] struct Extended {
        public Limits limits;
        public ulong readOps,writeOps,otherOps,readBytes,writeBytes,otherBytes;
        public UIntPtr processMemory,jobMemory,peakProcess,peakJob;
    }
    [StructLayout(LayoutKind.Sequential,CharSet=CharSet.Unicode)] struct StartInfo {
        public int cb; public string reserved,desktop,title;
        public int x,y,width,height,xChars,yChars,fill,flags; public short show,reserved2;
        public IntPtr reservedPtr,input,output,error;
    }
    [StructLayout(LayoutKind.Sequential)] struct ProcessInfo {public IntPtr process,thread;public int pid,tid;}
    [DllImport("kernel32",SetLastError=true)] static extern IntPtr CreateJobObject(IntPtr security,string name);
    [DllImport("kernel32",SetLastError=true)] static extern bool SetInformationJobObject(IntPtr job,int kind,ref Extended info,int size);
    [DllImport("kernel32",SetLastError=true)] static extern bool AssignProcessToJobObject(IntPtr job,IntPtr process);
    [DllImport("kernel32",SetLastError=true,CharSet=CharSet.Unicode)]
    static extern bool CreateProcess(string exe,System.Text.StringBuilder cmd,IntPtr sa,IntPtr ta,bool inherit,uint flags,IntPtr env,string cwd,ref StartInfo si,out ProcessInfo pi);
    [DllImport("kernel32",SetLastError=true)] static extern uint ResumeThread(IntPtr thread);
    [DllImport("kernel32",SetLastError=true)] static extern bool TerminateProcess(IntPtr process,uint code);
    [DllImport("kernel32")] static extern bool CloseHandle(IntPtr handle);
    static Exception Error(){return new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());}
    public static IntPtr NewJob(){
        IntPtr job=CreateJobObject(IntPtr.Zero,null); if(job==IntPtr.Zero)throw Error();
        Extended e=new Extended(); e.limits.flags=0x2000;  // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if(!SetInformationJobObject(job,9,ref e,Marshal.SizeOf(typeof(Extended)))){Exception ex=Error();CloseHandle(job);throw ex;}
        return job;
    }
    public static OwnedPlacementProcess StartOwned(IntPtr job,string exe,string args,string cwd){
        return Launch(job,exe,args,cwd,IntPtr.Zero,IntPtr.Zero,false);
    }
    public static OwnedPlacementProcess StartFitter(IntPtr job,string exe,string args,string cwd,string stdout,string stderr){
        using(var o=new System.IO.FileStream(stdout,System.IO.FileMode.CreateNew,System.IO.FileAccess.Write,System.IO.FileShare.Read|System.IO.FileShare.Inheritable))
        using(var e=new System.IO.FileStream(stderr,System.IO.FileMode.CreateNew,System.IO.FileAccess.Write,System.IO.FileShare.Read|System.IO.FileShare.Inheritable)){
            return Launch(job,exe,args,cwd,o.SafeFileHandle.DangerousGetHandle(),e.SafeFileHandle.DangerousGetHandle(),true);
        }
    }
    static OwnedPlacementProcess Launch(IntPtr job,string exe,string args,string cwd,IntPtr stdout,IntPtr stderr,bool redirect){
        StartInfo si=new StartInfo();si.cb=Marshal.SizeOf(typeof(StartInfo)); ProcessInfo pi;
        var cmd=new System.Text.StringBuilder("\""+exe+"\" "+args);
        if(redirect){si.flags=0x100;si.output=stdout;si.error=stderr;}
        if(!CreateProcess(exe,cmd,IntPtr.Zero,IntPtr.Zero,redirect,0x08000004,IntPtr.Zero,cwd,ref si,out pi))throw Error();
        try {
            if(!AssignProcessToJobObject(job,pi.process)||ResumeThread(pi.thread)==UInt32.MaxValue)throw Error();
            return new OwnedPlacementProcess(pi.process,pi.pid);
        } catch {TerminateProcess(pi.process,1);CloseHandle(pi.process);throw;}
        finally{CloseHandle(pi.thread);}
    }
    public static void Close(IntPtr job){CloseHandle(job);}
}
