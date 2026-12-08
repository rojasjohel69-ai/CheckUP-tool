# CheckUP-tool
CheckUp it's a system dashboard written in Python. The purpose is to centralize all you need to manage the OS, like services, processes, logs and information of each one
## Structure
The app has four sections
1. **Overview**: This is the first panel, it shows general system info, as the kernel, CPU, GPU, network adapters, battery, uptime and temperatures
2. **Services**: It's the second panel, this one shows info about every services, it includes a search bar and show details when you click on a specific service. You can also see the status, refresh and change the theme with Ctrl + P
3. **Logs**: It's similar as Services, but this third panel makes the same but for the logs in live mode
4. **Processes**: This panel shows the process of the system. It includes every user (root, standard, system)
5. **Files**: This is the editor of files, it's an early version. You can see files, edit, watch, create, remove and make new folders on the panel

**Usage**
To run the tool, you have to be in a python envoirment
```bash
python3 checkup.py
```

